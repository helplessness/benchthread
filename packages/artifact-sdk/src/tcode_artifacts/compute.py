"""Optional typed publication for installed, trusted Python tools.

The file client does not import this module. Install the 'compute' extra on
the execution host only. All callables are supplied by that host, never RPC.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import marshal
from types import CodeType
from dataclasses import dataclass
import inspect
import json
from pathlib import Path
import re
from typing import Callable, get_type_hints

from jsonschema import Draft202012Validator
from pydantic import BaseModel, create_model

from .space import fingerprint
from .workspace import input_layout

EXECUTION = dict(mode="remote-job", submitTool="submit_job", statusTool="get_job_status",
                 resultTool="get_job_result", lookupTool="lookup_job", cancelTool="cancel_job")
_NAME_OPTIONS = ({"by_name": True, "by_alias": False}
                 if "by_name" in inspect.signature(BaseModel.model_validate).parameters else {})


def _error_field(error):
    """Expose a bounded field location, never rejected input values or schema text."""
    path = list(error.absolute_path)
    names = []
    if error.validator == "required":
        names = [k for k in error.validator_value if k not in error.instance]
    elif error.validator == "additionalProperties":
        names = [k for k in error.instance if k not in error.schema.get("properties", {})]
    elif error.validator in ("oneOf", "anyOf"):
        names = [k for branch in error.validator_value if isinstance(branch, dict)
                 for k in branch.get("required", [])]
    if names:
        path.append("|".join(dict.fromkeys(names[:4])))
    field = ".".join(map(str, path))
    return field if re.fullmatch(r"[\w.|-]{1,96}", field) else "arguments"


@dataclass(frozen=True)
class File:
    """Declare file roles. Extensions guide chat matching unless explicitly enforced."""

    kind: str = "file"
    extensions: tuple[str, ...] = ()
    title: str = ""
    enforce_extensions: bool = False

    def __post_init__(self):
        if type(self.enforce_extensions) is not bool or self.enforce_extensions and not self.extensions:
            raise ValueError("enforcing formats requires file extensions")
        if self.kind not in {"file", "directory", "file_or_directory"}:
            raise ValueError("unsupported file kind")
        if any(not re.fullmatch(r"\.[a-zA-Z0-9.]+", s) for s in self.extensions):
            raise ValueError("invalid extension")

    def schema(self, source):
        def reference(directory):
            kind, key = ("artifact_bundle", "bundle_id") if directory else ("artifact", "artifact_id")
            properties = {"kind": {"const": kind}, key: {"type": "string", "minLength": 1},
                          "service_id": {"type": "string", "minLength": 1},
                          "version": {"type": "string"}, "space_id": {"type": "string"}}
            return {"type": "object", "properties": properties, "required": ["kind", key],
                    "additionalProperties": False}

        if "anyOf" in source:
            choices = [v for v in source["anyOf"] if v.get("type") != "null"]
            if len(choices) != 1:
                raise ValueError("ambiguous file cardinality")
            source = choices[0]
        many = source.get("type") == "array"
        scalar = source.get("items", {}) if many else source
        if scalar.get("type") != "string" or "prefixItems" in source:
            raise ValueError("expected a path or an ordered list of paths")
        ref = ({"oneOf": [reference(False), reference(True)]} if self.kind == "file_or_directory"
               else reference(self.kind == "directory"))
        if many:
            limit = min(64, source.get("maxItems", 64))
            minimum = max(1, source.get("minItems", 1))
            if minimum > limit:
                raise ValueError("unsupported file count")
            ref = dict(type="array", minItems=minimum, maxItems=limit, items=ref)
        if self.extensions:
            ref["x-file-extensions"] = list(self.extensions)
        if self.enforce_extensions:
            ref["x-enforce-file-extensions"] = True
        if self.title:
            ref["title"] = self.title
        return ref


def _inline(schema):
    """Expand only this model's local, finite type definitions."""
    definitions = schema.pop("$defs", {})
    remaining = 16384

    def visit(value, stack):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or len(stack) > 32:
            raise ValueError("expanded tool schema is too large")
        if isinstance(value, list):
            return [visit(x, stack) for x in value]
        if not isinstance(value, dict):
            return value
        node = {k: visit(v, stack) for k, v in value.items() if k != "$ref"}
        if "$ref" not in value:
            return node
        prefix = "#/$defs/"
        key = value["$ref"].removeprefix(prefix)
        if value["$ref"] != prefix + key or key not in definitions or key in stack:
            raise ValueError("expected a finite inline schema")
        return {**visit(definitions[key], stack | {key}), **node}

    return visit(schema, set())


def _host_path(schema):
    """Inspect type descriptions only, never user defaults, field names or examples."""
    if not isinstance(schema, dict):
        return False
    return (schema.get("format") in {"path", "file-path", "directory-path", "socket-path"}
            or any(_host_path(v) for v in schema.get("properties", {}).values())
            or any(_host_path(schema.get(k)) for k in ("items", "additionalProperties"))
            or any(_host_path(v) for k in ("oneOf", "anyOf", "allOf", "prefixItems")
                   for v in schema.get(k, [])))


def _business_schema(node):
    """Only explicit ownership metadata can hide a field, not a display hint.

    A bound runtime/deployment value must already have a trusted local default.
    Projecting an unsatisfied condition or accepting it from the wire is unsafe.
    """
    if not isinstance(node, dict):
        return
    props = node.get("properties", {})
    hidden = set()
    for name, prop in props.items():
        if not isinstance(prop, dict):
            continue
        source = prop.get("x-tmcp-source", "agent")
        if source in ("deployment", "runtime"):
            hidden.add(name)
        elif source != "agent":
            raise ValueError("unsupported parameter ownership")
        else:
            _business_schema(prop)
    if hidden:
        if (hidden.intersection(node.get("required", ())) or
                node.keys() & {"if", "then", "else", "allOf", "oneOf", "anyOf", "not",
                               "dependentRequired", "dependentSchemas", "patternProperties"}):
            raise ValueError("host fields require local defaults and independent validation")
        node["additionalProperties"] = False
        for name in hidden:
            del props[name]
    for key in ("items", "additionalProperties"):
        _business_schema(node.get(key))
    for key in ("oneOf", "anyOf", "allOf", "prefixItems"):
        for value in node.get(key, ()):
            _business_schema(value)


class Tool:
    """One original native function. A typed input_config model is also supported.

    Declare output='artifact-bundle-v1' for a function with an output_dir
    keyword. Only files below that directory are candidates for publication.
    """

    def __init__(self, fn: Callable, *, files: dict[str, File], output="json", name=None):
        self.fn = fn
        self.name = name or fn.__name__
        self.publishes = output == "artifact-bundle-v1"
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,100}", self.name)
                or output not in {"json", "artifact-bundle-v1"} or not isinstance(files, dict)
                or inspect.isgeneratorfunction(fn)
                or inspect.isasyncgenfunction(fn)):
            raise ValueError("expected a final-result function with an explicit file declaration")
        params = dict(inspect.signature(fn).parameters)
        hints = get_type_hints(fn, include_extras=True)
        self._output_path = hints.get("output_dir") is Path
        if any(p.kind not in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params.values()):
            raise ValueError("expected named business parameters")
        if self.publishes != ("output_dir" in params):
            raise ValueError("file output requires one host-owned output_dir parameter")
        params.pop("output_dir", None)
        model = hints.get("input_config")
        self.wrapper = (model if set(params) == {"input_config"} and isinstance(model, type)
                        and issubclass(model, BaseModel) else None)
        if self.wrapper:
            arguments_model = self.wrapper
        else:
            if not set(params) <= hints.keys():
                raise ValueError("type annotations are required")
            fields = {key: (hints[key], ... if p.default is inspect.Parameter.empty else p.default)
                      for key, p in params.items()}
            arguments_model = create_model("Arguments", **fields)
        self._arguments = arguments_model
        schema = _inline(arguments_model.model_json_schema(by_alias=False))
        if not _NAME_OPTIONS and schema != _inline(arguments_model.model_json_schema(by_alias=True)):
            raise ValueError("aliased parameters require pydantic >= 2.11")
        props = schema["properties"]
        if (not self.wrapper and params.keys() != props.keys()) or "output_dir" in props:
            raise ValueError("parameter collision")
        _business_schema(schema)
        if not files.keys() <= props.keys():
            raise ValueError("unknown file field")
        if any(_host_path(v) for k, v in props.items() if k not in files):
            raise ValueError("a host path requires an explicit top-level file declaration")
        schema["additionalProperties"] = False
        pointers = []
        for key, field in files.items():
            if not isinstance(field, File) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,100}", key):
                raise ValueError("unsupported file field")
            field_info = arguments_model.model_fields[key]
            if (field_info.default_factory is not None or
                    not field_info.is_required() and field_info.default is not None):
                raise ValueError("a file default cannot select a host path")
            props[key] = field.schema(props[key])
            pointers.append(dict(pointer="/" + key, kind=field.kind, transport="artifact"))
        Draft202012Validator.check_schema(schema)
        self._validator = Draft202012Validator(schema)
        self.required_formats = {k: tuple(f.extensions) for k, f in files.items() if f.enforce_extensions}
        self.entry = dict(name=self.name, inputSchema=schema, files=pointers,
                          argumentStyle="input_config" if self.wrapper else "flat",
                          output=dict(contract=output))

    def validate(self, arguments, *, station):
        """Never grant access to file-like shapes in ordinary JSON."""
        refs, _ = input_layout(self.entry["files"], arguments)
        check = dict(arguments)

        def placeholder(ref):
            key = "artifact_id" if ref["kind"] == "artifact" else "bundle_id"
            required = {"kind", key}
            pinned = required | {"service_id", "space_id", "version"}
            if (set(ref) != pinned and (station or set(ref) not in (required, required | {"service_id"}))
                    or not all(isinstance(s, str) and s for s in ref.values())):
                raise ValueError("invalid input reference")
            return {k: ref[k] for k in required}

        for slot in self.entry["files"]:
            key = slot["pointer"][1:]
            if key in check:
                value = check[key]
                if value is None:
                    raise ValueError("omit optional file fields without an input")
                check[key] = [placeholder(v) for v in value] if isinstance(value, list) else placeholder(value)
        error = next(self._validator.iter_errors(check), None)
        if error:
            raise ValueError(f"invalid {_error_field(error)} ({error.validator})")
        return refs

    def bind(self, values, output_dir):
        """Check native types after staging files and before claiming execution."""
        # The published schema uses native names, including in nested models.
        # A validation alias must not ignore a supplied value and use a default.
        parsed = self._arguments.model_validate(values, **_NAME_OPTIONS)
        # Keep native enums, Path lists and nested models intact. Omissions
        # belong to the original callable, including its own default objects.
        values = ({"input_config": parsed} if self.wrapper
                  else {key: getattr(parsed, key) for key in values})
        if self.publishes:
            values["output_dir"] = output_dir if self._output_path else str(output_dir)

        def invoke():
            # The worker invokes this closure in its own execution thread. A
            # coroutine returns the final value, not a second job receipt.
            if inspect.iscoroutinefunction(self.fn):
                result = asyncio.run(self.fn(**values))
            else:
                result = self.fn(**values)
                if inspect.isawaitable(result) or inspect.isasyncgen(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise ValueError("unexpected deferred result")
            if not self.publishes:
                if not isinstance(result, dict) or len(json.dumps(result, allow_nan=False).encode()) > 128 * 1024:
                    raise ValueError("expected a bounded JSON object")
                return result

        return invoke


def _implementation(fn):
    """Bind the loaded method body independently of sibling order and install path.

    The operator revision still identifies external assets, closures and
    dependencies. No executing, serializing or importing objects from the wire.
    """
    def stable(code):
        constants = tuple(stable(v) if isinstance(v, CodeType) else v for v in code.co_consts)
        return code.replace(co_filename="", co_firstlineno=1, co_consts=constants)

    code = getattr(fn, "__code__", None)
    if code is None:
        raise ValueError("a versioned Python function is required")
    return hashlib.sha256(marshal.dumps(stable(code), 2)).hexdigest()


def bind_execution(entry, revision):
    """Mark the station handshake on an independent copy. Personal calls keep their own protocol."""
    item = deepcopy(entry)
    schema = item["inputSchema"]
    if "x-execution-revision" in schema or "x-tcode-dispatch" in schema:
        raise ValueError("execution identity is reserved")
    schema["x-tcode-dispatch"] = "revision-v1"
    schema["x-execution-revision"] = fingerprint(revision, item)
    return item


def declaration(name, tools, revision):
    """Publish a versioned description. Tool order does not define identity."""
    if (not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name) or not revision
            or not 0 < len(tools) <= 100 or len({t.name for t in tools}) != len(tools)):
        raise ValueError("invalid service identity or duplicate method")
    entries = []
    descriptions = {}
    for tool in tools:
        entry = deepcopy(tool.entry)
        entry["inputSchema"]["x-tcode-arguments"] = "literal"
        entries.append(bind_execution(entry, [name, revision, _implementation(tool.fn)]))
        # Publish only the callable's public summary line, never inherited
        # documentation, internal notes or anything in the execution digest.
        doc = tool.fn.__doc__ if inspect.isroutine(tool.fn) else None
        if isinstance(doc, str) and doc.strip():
            line = " ".join(doc.strip().splitlines()[0].split())[:240]
            if line and line.isprintable():
                descriptions[tool.name] = line
    manifest = dict(version=1, server=name, execution=EXECUTION.copy(), tools=entries)
    if descriptions:
        manifest["toolDescriptions"] = descriptions
        if len(json.dumps(manifest)) > 262144:
            del manifest["toolDescriptions"]
    return manifest
