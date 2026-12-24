#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
# Build the exporter and importer deployment ZIPs into infra/build/.
#
# Dependencies from each package's requirements.txt are installed for the
# Lambda platform (manylinux, Python 3.12, the chosen architecture) - boto3 /
# botocore MUST be bundled: CAMPAIGN flows, module Settings and the Data Table
# APIs need a newer botocore model than the Lambda runtime ships.
#
# Usage: infra/scripts/package_lambdas.sh [arm64|x86_64]
set -euo pipefail

ARCH="${1:-arm64}"
case "$ARCH" in
  arm64)  PLATFORM="manylinux2014_aarch64" ;;
  x86_64) PLATFORM="manylinux2014_x86_64" ;;
  *) echo "architecture must be arm64 or x86_64" >&2; exit 2 ;;
esac
PYTHON_VERSION="3.12"
PYTHON="${PYTHON:-python3}"  # any Python >= 3.10 with pip

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="$ROOT/infra/build"
mkdir -p "$OUT"

build() {
  local name="$1"
  local pkg="$ROOT/lambdas/$name"
  local stage
  stage="$(mktemp -d)"
  trap 'rm -rf "$stage"' RETURN

  "$PYTHON" -m pip install --quiet --no-cache-dir \
    --platform "$PLATFORM" --implementation cp --python-version "$PYTHON_VERSION" \
    --only-binary=:all: --target "$stage" -r "$pkg/requirements.txt"

  # Flat layout: the handler is lambda_handler.handler at the ZIP root;
  # utils/ (importer) is the only sub-package. Tests and caches are excluded.
  (cd "$pkg/src" && rsync -a --prune-empty-dirs \
     --exclude 'tests/' --exclude '__pycache__/' --include '*/' --include '*.py' --exclude '*' ./ "$stage/")
  # Shared template contract and metrics helper (lambdas/shared), at the ZIP root.
  (cd "$ROOT/lambdas/shared" && rsync -a --exclude 'tests/' --exclude '__pycache__/' --include '*.py' --exclude '*' ./ "$stage/")
  if [ -d "$pkg/src/certs" ]; then
    cp -R "$pkg/src/certs" "$stage/"
  fi

  find "$stage" -name '__pycache__' -type d -prune -exec rm -rf {} +
  rm -f "$OUT/$name.zip"
  (cd "$stage" && zip -q -r -X "$OUT/$name.zip" .)
  echo "built $OUT/$name.zip ($(du -h "$OUT/$name.zip" | cut -f1))"
}

build contact-flow-exporter
build contact-flow-importer
