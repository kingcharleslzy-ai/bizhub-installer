"""Registry-generated, closed Owner command model for Business Agent semantic."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from jsonschema import Draft202012Validator

from .business_agent_registry import (
    runtime_fingerprint,
    get_runtime_record_spec,
    owner_command_contract_schema_for_record,
)


class OwnerCommandValidationError(ValueError):
    """Compiler/Owner shape drift. This is always a technical failure."""


def owner_command_schema_for_record(
    record_type: str,
) -> dict[str, Any]:
    schema = owner_command_contract_schema_for_record(record_type)
    schema["properties"]["runtime_fingerprint"][
        "const"
    ] = runtime_fingerprint()
    return schema


class OwnerCommandV1(dict[str, Any]):
    """Dict-compatible typed command so existing Owners consume one object."""

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
        *,
        agent_name: str | None = None,
    ) -> "OwnerCommandV1":
        raw = deepcopy(dict(value))
        record_type = str(raw.get("record_type") or "").strip()
        spec = get_runtime_record_spec(
            record_type,
            agent_name=agent_name,
        )
        if spec is None:
            raise OwnerCommandValidationError(
                "owner_command_runtime_record_missing:"
                f"{record_type or '<empty>'}"
            )
        validator = Draft202012Validator(
            owner_command_schema_for_record(record_type)
        )
        errors = sorted(
            validator.iter_errors(raw),
            key=lambda item: list(item.absolute_path),
        )
        if errors:
            error = errors[0]
            path = ".".join(
                str(item) for item in error.absolute_path
            ) or "$"
            raise OwnerCommandValidationError(
                "owner_command_schema_invalid:"
                f"{record_type}:{path}:{error.validator}"
            )
        return cls(raw)

    @property
    def record_type(self) -> str:
        return str(self["record_type"])

    @property
    def payload(self) -> dict[str, Any]:
        return self["payload"]

    def to_payload(self) -> dict[str, Any]:
        return deepcopy(dict(self))
