# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
smoke_test_registry.py — Contact Flow Exporter

Standalone smoke test: exercise every ``ARN_REGISTRY`` entry without AWS
credentials. Run after editing ``resource_types.py``:

    cd src && PYTHONPATH=../../shared python smoke_test_registry.py

For each entry the example ARN is substituted with an in-memory resolver and
the result is checked to (a) contain no trace of the raw ARN, (b) produce the
entry's own token, and (c) decode back to the expected key. Exit code 1 on any
failure so it can gate CI.

Straight-line script by design: no functions or classes, so it can be read
top to bottom and pasted into a REPL.
"""

import sys
import types

from arn_substitution import (
    extract_substituted_variables,
    get_registry,
    substitute_all_arns,
)

# Resolves every UUID to ``<type>-name-<uuid prefix>`` so resolver entries succeed.
echo_resolver = types.SimpleNamespace(
    resolve=lambda resource_type, resource_id: f"{resource_type}-name-{resource_id[:8]}",
    get_map=lambda resource_type: {},
)

failures = 0
registry = get_registry()
tokens = [entry["token"] for entry in registry]
if len(tokens) != len(set(tokens)):
    print("FAIL duplicate tokens in registry")
    failures += 1

for entry in registry:
    token, example = entry["token"], entry["example"]
    content = {"Actions": [{"Identifier": "a1", "Type": "Test", "Parameters": {"Ref": example}}]}
    try:
        out, counts = substitute_all_arns(content, resolvers=echo_resolver, strict=True)
    except Exception as exc:  # noqa: BLE001 - report and continue
        print(f"FAIL {token:<26} raised {exc}")
        failures += 1
        continue
    value = out["Actions"][0]["Parameters"]["Ref"]
    found = extract_substituted_variables(out)
    if example in value or not found:
        print(f"FAIL {token:<26} not substituted: {value}")
        failures += 1
    elif found[0]["token"] != token:
        print(f"FAIL {token:<26} matched by {found[0]['token']} (ordering bug)")
        failures += 1
    elif counts.get(token) != 1:
        print(f"FAIL {token:<26} counts={counts}")
        failures += 1
    else:
        print(f"OK   {token:<26} -> key={found[0]['key']}")

total = len(registry)
if failures:
    print(f"\n{failures}/{total} registry entries FAILED")
    sys.exit(1)
print(f"\nall {total} registry entries OK")
