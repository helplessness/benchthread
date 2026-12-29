"""The v1 site wire format. No worker credentials or host paths cross this boundary."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .inference import PROFILE, SHA, Strict, digest


def receipt_key(request_id, request_digest, origin_ref, target_id, target_version, contract_digest):
    """Correlate a local request with a receipt only inside the same verified account."""
    return digest([request_id, request_digest, origin_ref, target_id, target_version, contract_digest])


ROOT = "/api/v1/compute"
KEY = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
ROUTE = re.compile(
    ROOT
    + rf"/(?:targets(?:/{KEY})?|requests/{KEY}|jobs(?:/{KEY}(?:/(?:artifacts|events|actions(?:/{KEY})?))?)?)"
)
Key = Annotated[str, Field(pattern="^" + KEY + "$")]
Hash = Annotated[str, Field(pattern=SHA)]
Integer = Annotated[int, Field(ge=1, le=9007199254740991)]
TimeKey = Literal["queue_ms", "run_ms", "total_ms"]


def accepts(path, method):
    return bool(
        ROUTE.fullmatch(path)
        and (
            method == "GET"
            or method == "POST"
            and (path == ROOT + "/jobs" or re.fullmatch(ROOT + rf"/jobs/{KEY}/actions", path))
        )
    )


class FileInput(Strict):
    pointer: str = Field(pattern=r"^/", max_length=1024)
    ref: dict[str, str]
    size: int = Field(ge=0, le=9007199254740991)
    sha256: Hash


class BusinessContext(Strict):
    context_revision: Key
    values: dict[str, str]


MAX_INPUTS = 64


class Submission(Strict):
    request_id: Key
    target_id: Key
    target_version: Key
    contract_digest: Hash
    digest_profile: Literal["jcs-v1"]
    output_contract: Literal["json", "artifact-bundle-v1"]
    parameters: dict
    inputs: list[FileInput] = Field(max_length=MAX_INPUTS)
    origin_ref: Key
    time_limits: dict[TimeKey, Integer] | None = None
    call_context: BusinessContext | None = None

    @model_validator(mode="after")
    def explicit_values(self):
        if (
            "time_limits" in self.model_fields_set
            and not self.time_limits
            or "call_context" in self.model_fields_set
            and not self.call_context
        ):
            raise ValueError("invalid optional field")
        return self

    def checksum(self, scope):
        record = self.model_dump(exclude_none=True, exclude={"request_id", "digest_profile"})
        return digest(
            dict(profile=PROFILE, instance_id=scope[0], tenant_id=scope[1], user_id=scope[2], **record)
        )


class Action(Strict):
    operation_id: Key
    expected_revision: Integer
    attempt: Integer
    action: Literal["cancel", "pause", "resume"]

    def checksum(self, execution):
        return digest(
            dict(profile=PROFILE, execution_id=execution, **self.model_dump(exclude={"operation_id"}))
        )


def input_fact(pointer, receipt):
    manifest = receipt["manifest"]
    value = (
        digest(manifest)
        if manifest["kind"] == "artifact_bundle"
        else "sha256:" + manifest["files"][0]["sha256"]
    )
    return dict(pointer=pointer, ref=receipt["ref"], size=receipt["size"], sha256=value)


_KINDS = {
    "file": {"artifact"},
    "directory": {"artifact_bundle"},
    "file_or_directory": {"artifact", "artifact_bundle"},
}


def file_branches(schema, fields):
    """Keep the source operator for both file groups and mixed file/value pairs."""
    branches = []
    pairs = {}
    keys = set(fields)
    if not keys:
        return branches, pairs
    for operator in ("oneOf", "anyOf"):
        alternatives = schema.get(operator, ())
        if not alternatives:
            continue
        if not all(isinstance(branch, dict) for branch in alternatives):
            raise ValueError("unsupported attachment choice")
        groups = [set(branch.get("required", ())) for branch in alternatives]
        if not any((group | branch.get("properties", {}).keys()) & keys
                   for group, branch in zip(groups, alternatives)):
            continue
        if not all(set(branch) == {"required"} and group and group <= schema["properties"].keys()
                   for group, branch in zip(groups, alternatives)):
            raise ValueError("unsupported attachment choice")
        members = set.union(*groups)
        if members <= keys:
            branches.append((operator, groups))
        else:
            # Only two disjoint singleton alternatives can be decided from
            # the selected files alone. Never infer arbitrary JSON conditions.
            if (len(groups) != 2 or len(members) != 2
                    or any(len(g) != 1 for g in groups) or members.intersection(schema.get("required", ()))):
                raise ValueError("mixed attachment choice")
            left, = members & keys
            right, = members - keys
            if left in pairs or any(value == right for value, _ in pairs.values()):
                raise ValueError("overlapping attachment choices")
            pairs[left] = (right, operator)
    return branches, pairs


def file_count_bounds(prop):
    """The same non-empty list limits apply at registration, selection and admission."""
    if prop.get("type") != "array":
        return 1, 1
    low, high = prop.get("minItems", 1), prop.get("maxItems", MAX_INPUTS)
    if (type(low) is not int or type(high) is not int or low < 0
            or max(1, low) > min(MAX_INPUTS, high) or "prefixItems" in prop):
        raise ValueError("unsupported file list bounds")
    return max(1, low), min(MAX_INPUTS, high)


def file_fields(files, schema):
    """Only declared flat fields. A list expands to /field/0, /field/1, ... in order."""
    shapes = {}
    for entry in files:
        pointer, kind = entry["pointer"], entry["kind"]
        if (set(entry) != {"pointer", "kind", "transport"} or entry["transport"] != "artifact"
                or not re.fullmatch(r"/[a-zA-Z][a-zA-Z0-9_]{0,100}", pointer) or pointer in shapes):
            raise ValueError("invalid file declaration")
        prop = schema["properties"][pointer[1:]]
        repeated = prop.get("type") == "array"
        if repeated:
            file_count_bounds(prop)
            prop = prop["items"]
        variants = prop["oneOf"] if kind == "file_or_directory" else [prop]
        if not isinstance(variants, list) or len(variants) != len(_KINDS[kind]):
            raise ValueError("invalid file alternatives")
        actual = {v["properties"]["kind"]["const"] for v in variants if v["type"] == "object"}
        if actual != _KINDS[kind]:
            raise ValueError("invalid file type")
        shapes[pointer] = (actual, repeated)
    file_branches(schema, (p[1:] for p in shapes))
    return shapes


def valid_inputs(files, schema, task, *, files_only=False):
    """Check all placeholders against exactly one ordered immutable input manifest."""
    try:
        shapes = file_fields(files, schema)
        if not set(schema.get("required", ())) <= task.parameters.keys():
            return False
        if files_only and set(task.parameters) - {p[1:] for p in shapes}:
            return False
        if len(task.inputs) > MAX_INPUTS:
            return False
        # Only inspect presence constraints here. Full validation stays on the site.
        branches, pairs = file_branches(schema, (p[1:] for p in shapes))
        for left, (right, operator) in pairs.items():
            count = int(left in task.parameters) + int(right in task.parameters)
            if not count or (operator == "oneOf" and count != 1):
                return False
        for operator, groups in branches:
            count = sum(group <= task.parameters.keys() for group in groups)
            if not count or (operator == "oneOf" and count != 1):
                return False
        scope = None
        n = 0
        for pointer, (kinds, repeated) in shapes.items():
            if pointer[1:] not in task.parameters:
                continue
            value = task.parameters[pointer[1:]]
            values = value if repeated else [value]
            minimum, maximum = file_count_bounds(schema["properties"][pointer[1:]])
            if not isinstance(values, list) or not minimum <= len(values) <= maximum:
                return False
            for index, placeholder in enumerate(values):
                item = task.inputs[n]
                n += 1
                subject = (item.ref["service_id"], item.ref["space_id"])
                if not all(subject) or scope is not None and scope != subject:
                    return False
                scope = subject
                kind = item.ref["kind"]
                oid = "artifact_id" if kind == "artifact" else "bundle_id"
                if (item.pointer != (f"{pointer}/{index}" if repeated else pointer)
                        or kind not in kinds
                        or item.ref.keys() != {"kind", oid, "version", "space_id", "service_id"}
                        or placeholder != {"kind": kind, oid: item.ref[oid]}):
                    return False
        return n == len(task.inputs)
    except (TypeError, KeyError, IndexError, AttributeError, ValueError):
        return False
