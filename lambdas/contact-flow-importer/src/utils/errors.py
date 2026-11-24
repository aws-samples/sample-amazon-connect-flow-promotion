# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
utils/errors.py — Importer exception hierarchy

One base class so the Lambda can distinguish "the import contract was
violated" from infrastructure failures (botocore errors) in a single except.
``ImportError`` intentionally shadows the builtin *inside this module only*;
always import it explicitly (``from utils.errors import ImportError as
FlowImportError``) to keep call sites unambiguous.
"""


class ImportError(Exception):  # noqa: A001 - name mandated by the importer contract
    """Base class for every importer failure."""


class MappingError(ImportError):
    """A mapping store could not be read/written or returned malformed data."""


class FlowNotFoundError(ImportError):
    """A requested resource is not present in the export source."""


class FlowValidationError(ImportError):
    """An export document is malformed or violates the exporter contract."""
