#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Build a deliberately complex Amazon Connect demo: one main inbound flow that
references (almost) every kind of resource the exporter / importer handle.

What it creates (idempotent - find by name, create or update):

  ENVIRONMENT PREREQUISITES  (in BOTH the source and the target instance; these
  are environment resources the importer resolves by name but never creates)
    hours of operation  "CX Business Hours"
    queues              "CX Sales", "CX Support"
    user                "cx.demo.agent"          (agent routing)
    task template       "CX Follow-up"
    Lambda              "<env>-cx-customer-lookup" per environment, associated with
                        its instance (the importer swaps dev01- -> test01-)

  PROMOTABLE RESOURCES  (in the SOURCE instance only; exported, versioned in Git,
  promoted by the pipeline)
    view    "CX Customer Card"                 (customer-managed view)
    module  "CX Customer Lookup"               (invokes the Lambda)
    flows   "CX Queue Experience"   CUSTOMER_QUEUE
            "CX Customer Hold"      CUSTOMER_HOLD
            "CX Agent Whisper"      AGENT_WHISPER
            "CX Customer Whisper"   CUSTOMER_WHISPER
            "CX After Hours"        CONTACT_FLOW   (transfer target, task flow)
            "CX Main Inbound (Complex)"  CONTACT_FLOW - the one that ties it all together

Before building the main flow, every optional block type is checked on its own
in a throw-away flow in the TARGET instance (which the exporter does not watch,
so probes never reach the export bucket or the repository). Blocks Connect
rejects are left out and reported.

Usage:
  python3 build_complex_flow.py --region us-east-1 \
      --source-instance <uuid> --target-instance <uuid> \
      --source-env dev01 --target-env test01
"""

import argparse
import json
import secrets
import string
import time
import uuid

import boto3
from botocore.exceptions import ClientError

ROLE_NAME = "cx-demo-lookup-lambda-role"
LAMBDA_CODE = '''
def handler(event, context):
    """Connect expects a flat map of strings back."""
    params = (event.get("Details") or {}).get("Parameters") or {}
    return {"tier": "gold", "accountStatus": "active", "calledFrom": params.get("source", "unknown")}
'''


# ----------------------------------------------------------------------------- helpers
def find(pages, key, name, name_key="Name"):
    for page in pages:
        for item in page.get(key, []):
            if item.get(name_key) == name:
                return item
    return None


def paginate(client, op, **kw):
    return client.get_paginator(op).paginate(**kw)


def ensure_role(iam):
    try:
        return iam.get_role(RoleName=ROLE_NAME)["Role"]["Arn"]
    except iam.exceptions.NoSuchEntityException:
        trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
        arn = iam.create_role(RoleName=ROLE_NAME, AssumeRolePolicyDocument=json.dumps(trust),
                              Description="Demo lookup Lambda for the Connect promotion example")["Role"]["Arn"]
        iam.attach_role_policy(RoleName=ROLE_NAME, PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
        time.sleep(12)  # IAM propagation before Lambda can assume the role
        return arn


def ensure_lambda(lam, role_arn, name, instance_arn, account):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("index.py", LAMBDA_CODE)
    try:
        arn = lam.get_function(FunctionName=name)["Configuration"]["FunctionArn"]
    except lam.exceptions.ResourceNotFoundException:
        arn = lam.create_function(FunctionName=name, Runtime="python3.12", Handler="index.handler", Role=role_arn,
                                  Code={"ZipFile": buf.getvalue()}, Timeout=3, Architectures=["arm64"],
                                  Description="Connect promotion demo: customer lookup")["FunctionArn"]
        lam.get_waiter("function_active_v2").wait(FunctionName=name)
    try:
        lam.add_permission(FunctionName=name, StatementId="AllowConnect-" + instance_arn.rsplit("/", 1)[-1][:8],
                           Action="lambda:InvokeFunction", Principal="connect.amazonaws.com",
                           SourceArn=instance_arn, SourceAccount=account)
    except lam.exceptions.ResourceConflictException:
        pass
    return arn


class Instance:
    def __init__(self, connect, instance_id, region, account):
        self.c, self.id, self.region, self.account = connect, instance_id, region, account
        self.arn = f"arn:aws:connect:{region}:{account}:instance/{instance_id}"

    # ---- prerequisites
    def hours(self, name):
        item = find(paginate(self.c, "list_hours_of_operations", InstanceId=self.id), "HoursOfOperationSummaryList", name)
        if item:
            return item["Arn"]
        cfg = [{"Day": d, "StartTime": {"Hours": 8, "Minutes": 0}, "EndTime": {"Hours": 18, "Minutes": 0}}
               for d in ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY")]
        return self.c.create_hours_of_operation(InstanceId=self.id, Name=name, TimeZone="America/New_York",
                                                Config=cfg, Description="Promotion demo")["HoursOfOperationArn"]

    def queue(self, name, hours_arn):
        item = find(paginate(self.c, "list_queues", InstanceId=self.id, QueueTypes=["STANDARD"]), "QueueSummaryList", name)
        if item:
            return item["Arn"]
        return self.c.create_queue(InstanceId=self.id, Name=name, HoursOfOperationId=hours_arn.rsplit("/", 1)[-1],
                                   Description="Promotion demo")["QueueArn"]

    def user(self, username):
        item = find(paginate(self.c, "list_users", InstanceId=self.id), "UserSummaryList", username, "Username")
        if item:
            return item["Arn"]
        rp = find(paginate(self.c, "list_routing_profiles", InstanceId=self.id), "RoutingProfileSummaryList", "Basic Routing Profile")
        sp = find(paginate(self.c, "list_security_profiles", InstanceId=self.id), "SecurityProfileSummaryList", "Agent")
        alphabet = string.ascii_letters + string.digits
        password = "Cx1!" + "".join(secrets.choice(alphabet) for _ in range(20))  # never printed or stored  # pragma: allowlist secret
        return self.c.create_user(InstanceId=self.id, Username=username, Password=password,
                                  IdentityInfo={"FirstName": "CX", "LastName": "Demo Agent"},
                                  PhoneConfig={"PhoneType": "SOFT_PHONE"},
                                  SecurityProfileIds=[sp["Id"]], RoutingProfileId=rp["Id"])["UserArn"]

    def task_template(self, name):
        item = find(paginate(self.c, "list_task_templates", InstanceId=self.id), "TaskTemplates", name)
        if item:
            return item["Arn"]
        return self.c.create_task_template(InstanceId=self.id, Name=name, Description="Promotion demo follow-up task",
                                           Fields=[{"Id": {"Name": "Name"}, "Type": "NAME"}, {"Id": {"Name": "Description"}, "Type": "DESCRIPTION"}],
                                           Constraints={"RequiredFields": [{"Id": {"Name": "Name"}}]},
                                           ContactFlowId=self.flow_arn("Sample inbound flow (first contact experience)").rsplit("/", 1)[-1],
                                           Status="ACTIVE")["Arn"]

    def associate_lambda(self, arn):
        if arn not in self.c.list_lambda_functions(InstanceId=self.id).get("LambdaFunctions", []):
            self.c.associate_lambda_function(InstanceId=self.id, FunctionArn=arn)

    def prompt(self, name):
        return find(paginate(self.c, "list_prompts", InstanceId=self.id), "PromptSummaryList", name)["Arn"]

    def flow_arn(self, name):
        item = find(paginate(self.c, "list_contact_flows", InstanceId=self.id), "ContactFlowSummaryList", name)
        return item and item["Arn"]

    def flow_content(self, name):
        arn = self.flow_arn(name)
        return json.loads(self.c.describe_contact_flow(InstanceId=self.id, ContactFlowId=arn.rsplit("/", 1)[-1])["ContactFlow"]["Content"])

    # ---- promotable resources
    def put_flow(self, name, ftype, content, description):
        body = json.dumps(content)
        arn = self.flow_arn(name)
        if arn:
            self.c.update_contact_flow_content(InstanceId=self.id, ContactFlowId=arn.rsplit("/", 1)[-1], Content=body)
            return arn, "updated"
        return self.c.create_contact_flow(InstanceId=self.id, Name=name, Type=ftype, Content=body,
                                          Description=description)["ContactFlowArn"], "created"

    def put_module(self, name, content):
        item = find(paginate(self.c, "list_contact_flow_modules", InstanceId=self.id), "ContactFlowModulesSummaryList", name)
        if item:
            self.c.update_contact_flow_module_content(InstanceId=self.id, ContactFlowModuleId=item["Id"], Content=json.dumps(content))
            return item["Id"], "updated"
        return self.c.create_contact_flow_module(InstanceId=self.id, Name=name, Content=json.dumps(content),
                                                 Description="Promotion demo: customer lookup")["Id"], "created"

    def put_view(self, name, template, actions):
        item = find(paginate(self.c, "list_views", InstanceId=self.id, Type="CUSTOMER_MANAGED"), "ViewsSummaryList", name)
        content = {"Template": json.dumps(template), "Actions": actions}
        if item:
            self.c.update_view_content(InstanceId=self.id, ViewId=item["Id"], Status="PUBLISHED", Content=content)
            return item["Arn"], "updated"
        return self.c.create_view(InstanceId=self.id, Name=name, Status="PUBLISHED", Content=content,
                                  Description="Promotion demo customer card")["View"]["Arn"], "created"


# ----------------------------------------------------------------------------- flow building
def act(ident, atype, params, next_action=None, errors=(), conditions=()):
    t = {}  # terminal blocks (Disconnect, EndFlowExecution) must have NO transition keys at all
    if next_action:
        t["NextAction"] = next_action
        t["Errors"] = [{"NextAction": n, "ErrorType": e} for e, n in errors]
        t["Conditions"] = [{"NextAction": n, "Condition": {"Operator": op, "Operands": [v]}} for op, v, n in conditions]
    a = {"Identifier": ident, "Type": atype, "Transitions": t}
    if params is not None:
        a["Parameters"] = params
    return a


def flow(actions, start):
    meta = {a["Identifier"]: {"position": {"x": 200 + 240 * (i % 6), "y": 40 + 160 * (i // 6)}} for i, a in enumerate(actions)}
    return {"Version": "2019-10-30", "StartAction": start,
            "Metadata": {"entryPointPosition": {"x": 40, "y": 40}, "ActionMetadata": meta}, "Actions": actions}


def view_block(ident, view_arn, nxt, actions):
    return act(ident, "ShowView", {"ViewResource": {"Id": view_arn}, "InvocationTimeLimitSeconds": "300"}, nxt,
               errors=[("NoMatchingCondition", nxt), ("NoMatchingError", nxt), ("TimeLimitExceeded", nxt)],
               conditions=[("Equals", a, nxt) for a in actions])


def probe(inst, candidates):
    """Validate each candidate block alone in a scratch flow; return {name: bool}."""
    name = "zz-cx-block-probe"
    results = {}
    for label, block in candidates.items():
        b = json.loads(json.dumps(block))
        b["Identifier"] = "p1"
        # rewire every transition to the disconnect so the scratch flow is closed
        t = b["Transitions"]
        if "NextAction" in t:
            t["NextAction"] = "p2"
        for e in t.get("Errors", []):
            e["NextAction"] = "p2"
        for c in t.get("Conditions", []):
            c["NextAction"] = "p2"
        content = flow([b, act("p2", "DisconnectParticipant", {})], "p1")
        try:
            inst.put_flow(name, "CONTACT_FLOW", content, "scratch: block validation")
            results[label] = True
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidContactFlowException":
                raise
            results[label] = False
            reasons = "; ".join(p.get("message", "") for p in exc.response.get("problems", []))
            print(f"  block check SKIP {label}: {reasons or 'rejected'}")
    arn = inst.flow_arn(name)
    if arn:
        inst.c.delete_contact_flow(InstanceId=inst.id, ContactFlowId=arn.rsplit("/", 1)[-1])
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", required=True)
    ap.add_argument("--source-instance", required=True)
    ap.add_argument("--target-instance", required=True)
    ap.add_argument("--source-env", default="dev01")
    ap.add_argument("--target-env", default="test01")
    args = ap.parse_args()

    session = boto3.Session(region_name=args.region)
    account = session.client("sts").get_caller_identity()["Account"]
    connect, lam, iam = session.client("connect"), session.client("lambda"), session.client("iam")
    src = Instance(connect, args.source_instance, args.region, account)
    tgt = Instance(connect, args.target_instance, args.region, account)

    # ---------------------------------------------------------------- 1. prerequisites in both environments
    role = ensure_role(iam)
    env = {}
    for inst, env_name in ((src, args.source_env), (tgt, args.target_env)):
        hours = inst.hours("CX Business Hours")
        e = {
            "hours": hours,
            "sales": inst.queue("CX Sales", hours),
            "support": inst.queue("CX Support", hours),
            "agent": inst.user("cx.demo.agent"),
            "task_template": inst.task_template("CX Follow-up"),
            "lambda": ensure_lambda(lam, role, f"{env_name}-cx-customer-lookup", inst.arn, account),
            "beep": inst.prompt("Beep.wav"),
            "music": inst.prompt("Music_Jazz_MyTimetoFly_Inst.wav"),
        }
        inst.associate_lambda(e["lambda"])
        env[env_name] = e
        print(f"prerequisites ready in {env_name}: hours, 2 queues, agent user, task template, Lambda {e['lambda'].rsplit(':', 1)[-1]}")

    s = env[args.source_env]

    # ---------------------------------------------------------------- 2. block validation (in the TARGET, unwatched)
    t = env[args.target_env]
    tgt_queue_flow = tgt.flow_arn("Default customer queue")
    candidates = {
        "UpdateFlowLoggingBehavior": act("x", "UpdateFlowLoggingBehavior", {"FlowLoggingBehavior": "Enabled"}, "n"),
        "UpdateContactTextToSpeechVoice": act("x", "UpdateContactTextToSpeechVoice", {"TextToSpeechVoice": "Olivia", "TextToSpeechEngine": "Neural"}, "n", errors=[("NoMatchingError", "n")]),
        "MessageParticipant(SSML)": act("x", "MessageParticipant", {"SSML": "<speak>Welcome to the <emphasis>complex</emphasis> demo.</speak>"}, "n", errors=[("NoMatchingError", "n")]),
        "InvokeLambdaFunction(+attributes)": act("x", "InvokeLambdaFunction", {"LambdaFunctionARN": t["lambda"], "InvocationTimeLimitSeconds": "3", "LambdaInvocationAttributes": {"source": "main-flow"}}, "n", errors=[("NoMatchingError", "n")]),
        "CheckHoursOfOperation(explicit hours)": act("x", "CheckHoursOfOperation", {"HoursOfOperationId": t["hours"]}, "n", errors=[("NoMatchingError", "n")], conditions=[("Equals", "True", "n"), ("Equals", "False", "n")]),
        "UpdateContactEventHooks": act("x", "UpdateContactEventHooks", {"EventHooks": {"CustomerQueue": tgt_queue_flow}}, "n", errors=[("NoMatchingError", "n")]),
        "UpdateContactTargetQueue(agent)": act("x", "UpdateContactTargetQueue", {"AgentId": t["agent"]}, "n", errors=[("NoMatchingError", "n")]),
        "CreateTask(template)": act("x", "CreateTask", {"Name": "CX follow-up", "TaskTemplateId": t["task_template"], "ContactFlowId": tgt.flow_arn("Sample inbound flow (first contact experience)")}, "n", errors=[("NoMatchingError", "n")]),
        "ShowView(AWS-managed)": view_block("x", f"arn:aws:connect:{args.region}:aws:view/confirmation:1", "n", []),
        "Loop": act("x", "Loop", {"LoopCount": "2"}, "n", conditions=[("Equals", "ContinueLooping", "n"), ("Equals", "DoneLooping", "n")]),
    }
    ok = probe(tgt, candidates)
    for k, v in ok.items():
        if v:
            print(f"  block check OK   {k}")

    # ---------------------------------------------------------------- 3. promotable resources in the source
    view_arn, st = src.put_view(
        "CX Customer Card",
        {"Head": {"Title": "CX Customer Card", "Configuration": {"Layout": {"Columns": ["10", "2"]}}},
         "Body": [{"_id": "card", "Type": "Card", "Props": {"Id": "customer-card", "Heading": "$.CustomerName", "Description": "Tier: $.Tier", "Action": "Confirm"}, "Content": []},
                  {"_id": "skip", "Type": "Button", "Props": {"Action": "Skip"}, "Content": ["Skip"]}]},
        ["Confirm", "Skip"])
    print(f"view CX Customer Card: {st}")

    module_content = {
        "Version": "2019-10-30", "StartAction": "m1",
        "Metadata": {"entryPointPosition": {"x": 40, "y": 40}, "ActionMetadata": {"m1": {"position": {"x": 200, "y": 40}}, "m2": {"position": {"x": 460, "y": 40}}}},
        "Actions": [
            act("m1", "InvokeLambdaFunction", {"LambdaFunctionARN": s["lambda"], "InvocationTimeLimitSeconds": "3"}, "m2", errors=[("NoMatchingError", "m2")]),
            {"Identifier": "m2", "Type": "EndFlowModuleExecution", "Parameters": {}, "Transitions": {}},
        ],
        "Settings": {"InputParameters": [], "OutputParameters": [],
                     "Transitions": [{"DisplayName": "Success", "ReferenceName": "Success", "Description": ""},
                                     {"DisplayName": "Error", "ReferenceName": "Error", "Description": ""}]},
    }
    module_id, st = src.put_module("CX Customer Lookup", module_content)
    print(f"module CX Customer Lookup: {st}")

    typed = {}
    for name, ftype, base in (("CX Queue Experience", "CUSTOMER_QUEUE", "Default customer queue"),
                              ("CX Customer Hold", "CUSTOMER_HOLD", "Default customer hold"),
                              ("CX Agent Whisper", "AGENT_WHISPER", "Default agent whisper"),
                              ("CX Customer Whisper", "CUSTOMER_WHISPER", "Default customer whisper")):
        typed[ftype], st = src.put_flow(name, ftype, src.flow_content(base), f"Promotion demo {ftype.lower().replace('_', ' ')}")
        print(f"flow {name} ({ftype}): {st}")

    after_hours, st = src.put_flow("CX After Hours", "CONTACT_FLOW", flow([
        act("a1", "MessageParticipant", {"PromptId": s["beep"]}, "a2", errors=[("NoMatchingError", "a2")]),
        act("a2", "MessageParticipant", {"Text": "We are closed. Our hours are 8 to 6, Monday to Friday."}, "a3", errors=[("NoMatchingError", "a3")]),
        act("a3", "DisconnectParticipant", {}),
    ], "a1"), "Promotion demo after-hours message")
    print(f"flow CX After Hours: {st}")

    # ---------------------------------------------------------------- 4. the main flow
    A = []
    def add(block, label=None):
        if label is None or ok.get(label):
            A.append(block)
            return True
        return False

    # spine; each optional block falls through to the next one that exists, so ids are resolved at the end
    spine = []
    def S(block, label=None):
        if add(block, label):
            spine.append(block)

    S(act("s01", "UpdateFlowLoggingBehavior", {"FlowLoggingBehavior": "Enabled"}, "?"), "UpdateFlowLoggingBehavior")
    S(act("s02", "UpdateContactRecordingBehavior", {"RecordingBehavior": {"RecordedParticipants": ["Agent", "Customer"]}}, "?"))
    S(act("s03", "UpdateContactTextToSpeechVoice", {"TextToSpeechVoice": "Olivia", "TextToSpeechEngine": "Neural"}, "?", errors=[("NoMatchingError", "?")]), "UpdateContactTextToSpeechVoice")
    S(act("s04", "UpdateContactAttributes", {"Attributes": {"journey": "complex-demo", "sourceEnv": args.source_env}}, "?", errors=[("NoMatchingError", "?")]))
    S(act("s05", "InvokeFlowModule", {"FlowModuleId": module_id}, "?", errors=[("NoMatchingError", "?")]))
    lambda_params = {"LambdaFunctionARN": s["lambda"], "InvocationTimeLimitSeconds": "3"}
    if ok.get("InvokeLambdaFunction(+attributes)"):
        lambda_params["LambdaInvocationAttributes"] = {"source": "main-flow"}
    S(act("s06", "InvokeLambdaFunction", lambda_params, "?", errors=[("NoMatchingError", "?")]))
    S(act("s07", "UpdateContactAttributes", {"Attributes": {"customerTier": "$.External.tier", "accountStatus": "$.External.accountStatus"}}, "?", errors=[("NoMatchingError", "?")]))
    for i, (hook, ftype) in enumerate((("CustomerQueue", "CUSTOMER_QUEUE"), ("CustomerHold", "CUSTOMER_HOLD"),
                                       ("AgentWhisper", "AGENT_WHISPER"), ("CustomerWhisper", "CUSTOMER_WHISPER"))):
        S(act(f"h{i}", "UpdateContactEventHooks", {"EventHooks": {hook: typed[ftype]}}, "?", errors=[("NoMatchingError", "?")]))
    hours_params = {"HoursOfOperationId": s["hours"]} if ok.get("CheckHoursOfOperation(explicit hours)") else {}
    S(act("s12", "CheckHoursOfOperation", hours_params, "?", errors=[("NoMatchingError", "?")],
          conditions=[("Equals", "True", "?"), ("Equals", "False", "b_after")]))
    S(act("s13", "Compare", {"ComparisonValue": "$.Channel"}, "?", errors=[("NoMatchingCondition", "?")],
          conditions=[("Equals", "CHAT", "b_chat")]))
    S(act("s14", "DistributeByPercentage", None, "?", errors=[("NoMatchingCondition", "s15b")],
          conditions=[("NumberLessThan", "50", "s15a")]))
    # A/B greeting (both rejoin the menu)
    add(act("s15a", "MessageParticipant", {"PromptId": s["beep"]}, "s16", errors=[("NoMatchingError", "s16")]))
    if ok.get("MessageParticipant(SSML)"):
        add(act("s15b", "MessageParticipant", {"SSML": "<speak>Welcome to the <emphasis>complex</emphasis> demo.</speak>"}, "s16", errors=[("NoMatchingError", "s16")]))
    else:
        add(act("s15b", "MessageParticipant", {"Text": "Welcome to the complex demo."}, "s16", errors=[("NoMatchingError", "s16")]))
    menu_conditions = [("Equals", "1", "q_sales"), ("Equals", "2", "q_support"), ("Equals", "3", "cb1")]
    if ok.get("UpdateContactTargetQueue(agent)"):
        menu_conditions.append(("Equals", "4", "q_agent"))
    add(act("s16", "GetParticipantInput", {"Text": "Press 1 for sales, 2 for support, 3 for a callback, or 4 to reach your agent.",
                                           "StoreInput": "False", "InputTimeLimitSeconds": "5"}, "q_sales",
            errors=[("NoMatchingError", "q_sales"), ("NoMatchingCondition", "retry" if ok.get("Loop") else "q_sales"),
                    ("InputTimeLimitExceeded", "retry" if ok.get("Loop") else "q_sales")],
            conditions=menu_conditions))
    if ok.get("Loop"):  # ask again up to twice, then default to sales
        add(act("retry", "Loop", {"LoopCount": "2"}, "q_sales",
                conditions=[("Equals", "ContinueLooping", "retry_msg"), ("Equals", "DoneLooping", "q_sales")]))
        add(act("retry_msg", "MessageParticipant", {"Text": "Sorry, I did not get that."}, "s16", errors=[("NoMatchingError", "s16")]))
    add(act("q_sales", "UpdateContactTargetQueue", {"QueueId": s["sales"]}, "s17", errors=[("NoMatchingError", "s17")]))
    add(act("q_support", "UpdateContactTargetQueue", {"QueueId": s["support"]}, "s17", errors=[("NoMatchingError", "s17")]))
    if ok.get("UpdateContactTargetQueue(agent)"):
        add(act("q_agent", "UpdateContactTargetQueue", {"AgentId": s["agent"]}, "s19", errors=[("NoMatchingError", "q_sales")]))
    # callback branch
    add(act("cb1", "UpdateContactTargetQueue", {"QueueId": s["support"]}, "cb2", errors=[("NoMatchingError", "busy")]))
    add(act("cb2", "UpdateContactCallbackNumber", {"CallbackNumber": "$.CustomerEndpoint.Address"}, "cb3",
            errors=[("InvalidCallbackNumber", "busy"), ("CallbackNumberNotDialable", "busy")]))
    add(act("cb3", "CreateCallbackContact", {"InitialCallDelaySeconds": "5", "MaximumConnectionAttempts": "2", "RetryDelaySeconds": "600"},
            "cb4", errors=[("NoMatchingError", "busy")]))
    add(act("cb4", "MessageParticipant", {"Text": "Thanks, we will call you back."}, "dsc", errors=[("NoMatchingError", "dsc")]))
    # queue health check, priority, transfer
    task_params = {"Name": "CX follow-up", "ContactFlowId": after_hours, "Description": "Queue was too busy; follow up with the customer."}
    if ok.get("CreateTask(template)"):
        task_params["TaskTemplateId"] = s["task_template"]
    add(act("s17", "CheckMetricData", {"MetricType": "OldestContactInQueueAgeSeconds"}, "s18",
            errors=[("NoMatchingCondition", "task"), ("NoMatchingError", "s18")],
            conditions=[("NumberLessThan", "300", "s18")]))
    add(act("task", "CreateTask", task_params, "s18", errors=[("NoMatchingError", "s18")]))
    add(act("s18", "UpdateContactRoutingBehavior", {"QueuePriority": "1"}, "s19"))
    add(act("s19", "TransferContactToQueue", None, "busy", errors=[("NoMatchingError", "busy"), ("QueueAtCapacity", "busy")]))
    add(act("busy", "MessageParticipant", {"Text": "Sorry, we cannot take your call right now."}, "dsc", errors=[("NoMatchingError", "dsc")]))
    # branches
    add(act("b_after", "TransferToFlow", {"ContactFlowId": after_hours}, "dsc", errors=[("NoMatchingError", "dsc")]))
    chat_next = "s14"
    if ok.get("ShowView(AWS-managed)"):
        add(view_block("b_chat2", f"arn:aws:connect:{args.region}:aws:view/confirmation:1", "s14", []))
        chat_next = "b_chat2"
    add(view_block("b_chat", view_arn + ":$LATEST", chat_next, ["Confirm", "Skip"]))
    add(act("dsc", "DisconnectParticipant", {}))

    # resolve the spine's "?" placeholders to the next spine block
    for i, block in enumerate(spine):
        nxt = spine[i + 1]["Identifier"] if i + 1 < len(spine) else "s15a"
        tr = block["Transitions"]
        if tr.get("NextAction") == "?":
            tr["NextAction"] = nxt
        for e in tr.get("Errors", []):
            if e["NextAction"] == "?":
                e["NextAction"] = nxt
        for c in tr.get("Conditions", []):
            if c["NextAction"] == "?":
                c["NextAction"] = nxt

    main_flow = flow(A, spine[0]["Identifier"])
    arn, st = src.put_flow("CX Main Inbound (Complex)", "CONTACT_FLOW", main_flow,
                           "Promotion demo: references queues, hours, prompts, Lambda, module, views, typed flows, agent, task template")
    types = sorted({a["Type"] for a in A})
    print(f"flow CX Main Inbound (Complex): {st} - {len(A)} blocks, {len(types)} block types")
    print("  " + ", ".join(types))


if __name__ == "__main__":
    main()
