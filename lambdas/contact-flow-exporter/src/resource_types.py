# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
resource_types.py — Declarative ARN registry for the Contact Flow Exporter
================================================================================

This is the ONLY file that should change when a new resource type needs to be
tokenised. The substitution engine (``arn_substitution.py``) is entirely driven
by this list and never hardcodes a resource type.

Entry schema
------------
token       Unique token name. Also used as the SSM path segment on the import
            side (``/connect-flow-promotion/{env}/flow-mappings/{token}/{key}``) so it must stay
            stable once published.
pattern     Regex matching the full ARN. Use the literal placeholders
            ``{region}``, ``{account}`` and ``{instance_id}``; the engine renders
            them as generic regexes. ``{instance_id}`` deliberately matches ANY
            instance UUID - flows routinely reference resources that live in a
            different Connect instance and those ARNs must be tokenised too.
key_groups  Capture-group numbers joined with "/" to form the encoded key.
resolver    True when the captured value is a Connect UUID that must be swapped
            for a stable Name before encoding. That swap is what makes the
            export portable: UUIDs differ per instance, names do not.
note        Human-readable description.
example     A representative ARN, exercised by ``smoke_test_registry.py`` and
            the unit tests so every entry is proven to match.

Ordering rules
--------------
Entries are applied top to bottom. Longer / more specific paths MUST come
first (``contact_flow_module`` before ``contact_flow``, ``bedrock_agent_alias``
before ``bedrock_agent``) so a broad pattern never consumes a narrower ARN.
"""

from typing import Dict, List

# Reusable fragments - kept here so examples and patterns stay in sync.
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_EX_IID = "11111111-2222-3333-4444-555555555555"
_EX_RID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_EX_ACCT = "123456789012"
_EX_REGION = "us-east-1"
_CONNECT_PREFIX = r"arn:aws[a-z-]{0,10}:connect:{region}:{account}:instance/{instance_id}"
_EX_CONNECT = f"arn:aws:connect:{_EX_REGION}:{_EX_ACCT}:instance/{_EX_IID}"
#: Instance-scoped Connect pattern; ``{segment}`` is replaced per entry below
#: (kept as data, not a helper function, so this module stays data-only).
_CONNECT_SEGMENT = _CONNECT_PREFIX + r"/{segment}/(" + _UUID + r")"


ARN_REGISTRY: List[Dict] = [
    # ------------------------------------------------------------------
    # External AWS services - the captured value is already a stable name
    # (or a pair of IDs the importer maps via overrides), so no resolver.
    # ------------------------------------------------------------------
    {
        "token": "lambda",
        "pattern": r"arn:aws[a-z-]{0,10}:lambda:{region}:{account}:function:([\w.-]+(?::[\w$.-]+)?)",
        "key_groups": [1],
        "resolver": False,
        "note": "AWS Lambda function ARN (optionally version/alias qualified)",
        "example": f"arn:aws:lambda:{_EX_REGION}:{_EX_ACCT}:function:dev01-ivr-lookup",
    },
    {
        "token": "lex_bot_alias",
        "pattern": r"arn:aws[a-z-]{0,10}:lex:{region}:{account}:bot-alias/([A-Z0-9]{10})/([A-Z0-9]{10})",
        "key_groups": [1, 2],
        "resolver": False,
        "note": "Amazon Lex V2 bot alias ARN - encodes BOT_ID/ALIAS_ID",
        "example": f"arn:aws:lex:{_EX_REGION}:{_EX_ACCT}:bot-alias/ABCDEFGHIJ/TSTALIASID",
    },
    {
        "token": "bedrock_agent_alias",
        "pattern": r"arn:aws[a-z-]{0,10}:bedrock:{region}:{account}:agent-alias/([A-Z0-9]{10})/([A-Z0-9]{10})",
        "key_groups": [1, 2],
        "resolver": False,
        "note": "Amazon Bedrock agent alias ARN - must precede bedrock_agent",
        "example": f"arn:aws:bedrock:{_EX_REGION}:{_EX_ACCT}:agent-alias/AGENT12345/ALIAS12345",
    },
    {
        "token": "bedrock_agent",
        "pattern": r"arn:aws[a-z-]{0,10}:bedrock:{region}:{account}:agent/([A-Z0-9]{10})",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon Bedrock agent ARN",
        "example": f"arn:aws:bedrock:{_EX_REGION}:{_EX_ACCT}:agent/AGENT12345",
    },
    {
        "token": "sns_topic",
        "pattern": r"arn:aws[a-z-]{0,10}:sns:{region}:{account}:([\w.-]+)",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon SNS topic ARN",
        "example": f"arn:aws:sns:{_EX_REGION}:{_EX_ACCT}:dev01-contact-events",
    },
    {
        "token": "sqs_queue",
        "pattern": r"arn:aws[a-z-]{0,10}:sqs:{region}:{account}:([\w.-]+)",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon SQS queue ARN",
        "example": f"arn:aws:sqs:{_EX_REGION}:{_EX_ACCT}:dev01-callbacks.fifo",
    },
    {
        "token": "kinesis_stream",
        "pattern": r"arn:aws[a-z-]{0,10}:kinesis:{region}:{account}:stream/([\w.-]+)",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon Kinesis data stream ARN",
        "example": f"arn:aws:kinesis:{_EX_REGION}:{_EX_ACCT}:stream/dev01-ctr-stream",
    },
    {
        "token": "firehose",
        "pattern": r"arn:aws[a-z-]{0,10}:firehose:{region}:{account}:deliverystream/([\w.-]+)",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon Data Firehose delivery stream ARN",
        "example": f"arn:aws:firehose:{_EX_REGION}:{_EX_ACCT}:deliverystream/dev01-ctr-firehose",
    },
    {
        "token": "s3_bucket",
        "pattern": r"arn:aws[a-z-]{0,10}:s3:::([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon S3 bucket ARN (object paths after the bucket are left in place)",
        "example": "arn:aws:s3:::dev01-connect-recordings",
    },
    # ------------------------------------------------------------------
    # Amazon Q in Connect (Wisdom)
    # ------------------------------------------------------------------
    {
        "token": "wisdom_knowledge_base",
        "pattern": r"arn:aws[a-z-]{0,10}:wisdom:{region}:{account}:knowledge-base/(" + _UUID + r")",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon Q in Connect knowledge base ARN",
        "example": f"arn:aws:wisdom:{_EX_REGION}:{_EX_ACCT}:knowledge-base/{_EX_RID}",
    },
    {
        "token": "wisdom_assistant",
        "pattern": r"arn:aws[a-z-]{0,10}:wisdom:{region}:{account}:assistant/(" + _UUID + r")",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon Q in Connect assistant ARN",
        "example": f"arn:aws:wisdom:{_EX_REGION}:{_EX_ACCT}:assistant/{_EX_RID}",
    },
    # ------------------------------------------------------------------
    # Amazon Connect Cases
    # ------------------------------------------------------------------
    {
        "token": "cases_domain",
        "pattern": r"arn:aws[a-z-]{0,10}:cases:{region}:{account}:domain/(" + _UUID + r")",
        "key_groups": [1],
        "resolver": False,
        "note": "Amazon Connect Cases domain ARN",
        "example": f"arn:aws:cases:{_EX_REGION}:{_EX_ACCT}:domain/{_EX_RID}",
    },
    # ------------------------------------------------------------------
    # Amazon Connect instance resources - UUID resolved to Name.
    # Longest / most specific paths first.
    # ------------------------------------------------------------------
    {
        "token": "contact_flow_module",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "flow-module"),
        "key_groups": [1],
        "resolver": True,
        "note": "Contact flow module ARN - must precede contact_flow",
        "example": f"{_EX_CONNECT}/flow-module/{_EX_RID}",
    },
    {
        "token": "contact_flow",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "contact-flow"),
        "key_groups": [1],
        "resolver": True,
        "note": "Contact flow ARN (all ContactFlowTypes)",
        "example": f"{_EX_CONNECT}/contact-flow/{_EX_RID}",
    },
    {
        "token": "queue",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "queue"),
        "key_groups": [1],
        "resolver": True,
        "note": "Queue ARN",
        "example": f"{_EX_CONNECT}/queue/{_EX_RID}",
    },
    {
        "token": "routing_profile",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "routing-profile"),
        "key_groups": [1],
        "resolver": True,
        "note": "Routing profile ARN",
        "example": f"{_EX_CONNECT}/routing-profile/{_EX_RID}",
    },
    {
        "token": "user",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "agent"),
        "key_groups": [1],
        "resolver": True,
        "note": "User (agent) ARN - resolved to Username",
        "example": f"{_EX_CONNECT}/agent/{_EX_RID}",
    },
    {
        "token": "evaluation_form",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "evaluation-form"),
        "key_groups": [1],
        "resolver": True,
        "note": "Evaluation form ARN - resolved to Title",
        "example": f"{_EX_CONNECT}/evaluation-form/{_EX_RID}",
    },
    {
        "token": "hours_of_operation",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "operating-hours"),
        "key_groups": [1],
        "resolver": True,
        "note": "Hours of operation ARN",
        "example": f"{_EX_CONNECT}/operating-hours/{_EX_RID}",
    },
    {
        "token": "quick_connect",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "transfer-destination"),
        "key_groups": [1],
        "resolver": True,
        "note": "Quick connect ARN",
        "example": f"{_EX_CONNECT}/transfer-destination/{_EX_RID}",
    },
    {
        "token": "prompt",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "prompt"),
        "key_groups": [1],
        "resolver": True,
        "note": "Prompt ARN",
        "example": f"{_EX_CONNECT}/prompt/{_EX_RID}",
    },
    {
        "token": "security_profile",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "security-profile"),
        "key_groups": [1],
        "resolver": True,
        "note": "Security profile ARN",
        "example": f"{_EX_CONNECT}/security-profile/{_EX_RID}",
    },
    {
        "token": "task_template",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "task-template"),
        "key_groups": [1],
        "resolver": True,
        "note": "Task template ARN",
        "example": f"{_EX_CONNECT}/task-template/{_EX_RID}",
    },
    {
        "token": "data_table",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "data-table"),
        "key_groups": [1],
        "resolver": True,
        "note": "Data Table ARN (bare Data Table UUIDs are handled separately)",
        "example": f"{_EX_CONNECT}/data-table/{_EX_RID}",
    },
    {
        "token": "view",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "view"),
        "key_groups": [1],
        "resolver": True,
        "note": "Customer-managed view ARN (version qualifier stays outside the token)",
        "example": f"{_EX_CONNECT}/view/{_EX_RID}",
    },
    {
        "token": "aws_view",
        "pattern": r"arn:aws[a-z-]{0,10}:connect:{region}:aws:view/([\w-]+)",
        "key_groups": [1],
        # AWS-managed views are addressed by a stable name that is identical in
        # every instance, so there is no UUID to resolve.
        "resolver": False,
        "note": "AWS-managed view ARN (e.g. standard-form) - name is already stable",
        "example": f"arn:aws:connect:{_EX_REGION}:aws:view/standard-form",
    },
    {
        "token": "agent_status",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "agent-state"),
        "key_groups": [1],
        "resolver": True,
        "note": "Agent status ARN",
        "example": f"{_EX_CONNECT}/agent-state/{_EX_RID}",
    },
    {
        "token": "phone_number",
        # Claimed numbers live outside the instance path; legacy ARNs live inside.
        "pattern": (
            r"arn:aws[a-z-]{0,10}:connect:{region}:{account}:"
            r"(?:instance/{instance_id}/)?phone-number/(" + _UUID + r")"
        ),
        "key_groups": [1],
        "resolver": True,
        "note": "Phone number ARN - resolved to the E.164 number",
        "example": f"arn:aws:connect:{_EX_REGION}:{_EX_ACCT}:phone-number/{_EX_RID}",
    },
    {
        "token": "integration_association",
        "pattern": _CONNECT_SEGMENT.replace("{segment}", "integration-association"),
        "key_groups": [1],
        "resolver": True,
        "note": "Integration association ARN - resolved to the integrated resource name",
        "example": f"{_EX_CONNECT}/integration-association/{_EX_RID}",
    },
]
