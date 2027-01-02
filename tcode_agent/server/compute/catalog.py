"""Resolve approved Job Protocol targets from the server's MCP configuration."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path

from jsonschema import SchemaError, ValidationError

from ...mcp.dynamic_headers import context_schema, render, validate_rules
from ...plugin_sdk.testing import _async_target_validator
from ...protocol.compute import KEY, Submission, file_fields, valid_inputs
from ...protocol.inference import PROFILE, decode, digest
from ...providers.site_transport import approved_mcp, mcp_endpoint
from ..job_protocol import _digest, _errors, _file_contract, _schema

CONFIG = "TCODE_SITE_COMPUTE"
MAX_TARGETS = 100
DEFAULTS = {"queue_ms": 60000, "run_ms": 300000, "total_ms": 420000}
NETWORK = {"submit": 10000, "query": 10000, "cancel": 10000}
HTTPS_NETWORK_MS = 30_000


def discovery_seconds(url, *, per_call=False):
    # Initialization, list_tools and the declaration may each need a TLS round trip.
    if url.startswith("https://"):
        return HTTPS_NETWORK_MS / 1000
    return 10 if per_call else 12


class Rejected(Exception):
    def __init__(self, status=400, code="invalid_request"):
        super().__init__(code)
        self.status = status
        self.code = code


class FieldError(Rejected):
    """Only expose a declared path and a schema rule, never values or arbitrary keys."""

    def __init__(self, schema, field, message):
        super().__init__()
        path = []
        for key in field.split("."):
            if not isinstance(schema, dict) or not re.fullmatch(r"[\w-]{1,96}", key):
                break
            if key in schema.get("properties", {}):
                schema = schema["properties"][key]
            elif key.isdecimal() and schema.get("type") == "array":
                schema = schema.get("items")
            else:
                break
            path.append(key)
        self.field = ".".join(path)[:96] or "arguments"
        self.reason = message

    def public(self):
        return dict(field=self.field, message=self.reason)


def validate_parameters(schema, arguments):
    if errors := _errors(schema, arguments):
        raise FieldError(schema, **errors[0])


def require(value, status=400, reason="invalid_request"):
    if not value:
        raise Rejected(status, reason)


def _number(value, maximum=86400000):
    require(type(value) is int and 1 <= value <= maximum)
    return value


# The envelope and the execution environment, never business arguments.
# Keep the legacy, independent MCP schema and task readers unchanged.
_HOST_FIELDS = {
    "target_server", "target_tool", "target_version", "request_id", "execution_id", "run_id",
    "workspace_id", "workspace_root", "workdir", "output_dir", "user_id", "tenant_id",
    "artifact_id", "bundle_id", "space_id", "service_id", "session_id", "job_protocol_token",
    "token", "authorization", "headers", "api_key", "credential", "command", "env",
}


def is_business_field(key, value):
    """Shared host boundary for declared tool parameters."""
    return (isinstance(key, str) and not key.casefold().startswith("_tcode_")
            and key.removeprefix("__").casefold() not in _HOST_FIELDS
            and (not isinstance(value, dict) or value.get("x-tmcp-source", "agent") == "agent"))


def business_fields(schema):
    """Station capabilities are explicit, including for schemas that permit extra keys."""
    props = schema.get("properties", {})
    require(isinstance(props, dict) and all(is_business_field(k, v) for k, v in props.items()),
            422, "reserved_parameter")
    return props


def _read(path):
    st = path.lstat()
    require(
        path.is_absolute()
        and path.resolve() == path
        and stat.S_ISREG(st.st_mode)
        and st.st_nlink == 1
        and (os.name != "posix" or st.st_uid in (0, os.geteuid()))
        and st.st_size <= 256000
        and not st.st_mode & 0o022
    )
    return decode(path.read_bytes())


# Remember only successful checks of immutable declaration content. Never retain
# credentials, policy, a live target, or schema objects handed out to callers.
_checked: dict[bytes, set[tuple[str, str]]] = {}
_checked_lock = threading.Lock()


def _checked_tool(raw, plugin_target, name):
    encoded = json.dumps(raw, separators=(",", ":"), allow_nan=False).encode()
    key = hashlib.sha256(encoded).digest()
    method = (plugin_target, name)
    with _checked_lock:
        checked = _checked.get(key)
        known = checked is not None and method in checked
    if checked is None:
        _async_target_validator().validate(raw)
    (target,) = [t for t in raw["targets"] if t["id"] == plugin_target]
    (tool,) = [t for t in target["tools"] if t["name"] == name]
    if not known:
        _schema(tool["inputSchema"])
        with _checked_lock:
            # One declaration can contain many methods. Each input schema
            # still needs its own check. Fit a full registry across one edit.
            _checked.setdefault(key, set()).add(method)
            if len(_checked) > MAX_TARGETS * 2:
                _checked.pop(next(iter(_checked)))
    return target, tool


def _entry(entry, config=None, *, declaration=None, bearer=""):
    """Compile both static deployments and discovered MCPs through the same validator."""
    raw = declaration
    if raw is None:
        path = Path(entry["declaration"])
        if not path.is_absolute():
            path = config.parent / path
        raw = _read(path)
    target, tool = _checked_tool(raw, entry["plugin_target"], entry["tool"])
    execution = target["execution"]
    require(execution["mode"] == "remote-job")
    schema = tool["inputSchema"]
    files = tool["files"]
    # The remote-job envelope always carries business arguments. Only a
    # receiver that invokes a native method applies its input_config wrapper.
    require(isinstance(files, list) and tool.get("argumentStyle", "flat") in ("flat", "input_config"))
    business_fields(schema)
    if "x-tcode-dispatch" in schema:
        require(schema["x-tcode-dispatch"] == "revision-v1"
                and isinstance(schema.get("x-execution-revision"), str)
                and re.fullmatch("[a-f0-9]{64}", schema["x-execution-revision"]),
                409, "contract_changed")
    publishes = tool["output"]["contract"] == "artifact-bundle-v1"
    meta = _file_contract(entry["id"].lower(), tool["name"], files)
    try:
        file_fields(files, schema)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Rejected(409, "contract_changed") from None
    rules = validate_rules(target.get("dynamic_headers", {}), {"X-TCode-File-Grant": "", "X-TCode-Output": ""})
    try:
        # Revoking a private route must not remove its receipt reader or
        # prevent unrelated services from starting. Never dispatch via it.
        addr = mcp_endpoint(entry["url"], historical=True)
        if not approved_mcp(addr):
            entry = {**entry, "enabled": False}
    except ValueError:
        raise Rejected(400, "invalid_endpoint") from None
    require(all(re.fullmatch(KEY, entry[k]) for k in ("id", "revision", "instance")))
    # Pin the route, remote method names, raw declaration and policy on business variables.
    mapping = dict(
        instance=entry["instance"],
        url=addr,
        execution=execution,
        tool=tool,
        rules=rules,
        version=entry["revision"],
        variables=entry.get("values", {}),
        start=entry.get("run_origin", "intent"),
        token_name=entry.get("token_env", ""),
    )
    require(mapping["start"] in ("intent", "started"))
    require(not mapping["token_name"] or re.fullmatch("TCODE_COMPUTE_[A-Z0-9_]+", mapping["token_name"]))
    require(not (files or publishes) or mapping["token_name"] or bearer)
    if "output_budget" in entry:
        budget = entry["output_budget"]
        require(publishes and isinstance(budget, dict) and set(budget) == {"bytes", "members"})
        mapping["output_budget"] = dict(bytes=_number(budget["bytes"], 500 * 1024**2),
                                        members=_number(budget["members"], 1024))
    target_version = "v1-" + digest(mapping)[7:]
    spec = dict(
        profile=PROFILE,
        target_id=entry["id"],
        target_version=target_version,
        input_schema=schema,
        files=files,
        output=tool["output"],
    )
    if rules:
        require(re.fullmatch(KEY, entry["context_revision"]))
        spec.update(call_context_schema=context_schema(rules), context_revision=entry["context_revision"])
        require(set(mapping["variables"]) == set(spec["call_context_schema"]["properties"]))
        require(
            all(
                isinstance(v, list) and v and all(isinstance(x, str) for x in v)
                for v in mapping["variables"].values()
            )
        )
    else:
        require(not mapping["variables"] and "context_revision" not in entry)
    contract = digest(spec)
    require(
        entry.get("contract_digest", contract) == contract
        and entry.get("files_hash", meta["files_hash"]) == meta["files_hash"]
        and entry.get("schema_hash", _digest(schema)) == _digest(schema)
    )
    require(
        isinstance(entry["members"], dict)
        and all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in entry["members"].values())
    )
    limits = entry.get("time_limits", DEFAULTS)
    require(isinstance(limits, dict) and set(limits) == set(DEFAULTS))
    fixed = entry.get("fixed_limits", [])
    require(isinstance(fixed, list) and all(isinstance(v, str) and v in limits for v in fixed))
    for v in limits.values():
        _number(v)
    actions = ["cancel"] if execution.get("cancelTool") else []
    public = dict(
        **spec,
        contract_digest=contract,
        files_hash=meta["files_hash"],
        schema_hash=_digest(schema),
        label=entry.get("label", tool["name"]),
        tool=tool["name"],
        actions=actions,
        time_limits=limits,
        run_origin=mapping["start"],
        external=entry.get("external", False) is True,
    )
    require(
        isinstance(public["label"], str) and public["label"].isprintable() and 0 < len(public["label"]) <= 100
    )
    return Target(public, mapping, entry, bearer)


@dataclass(frozen=True)
class Target:
    info: dict
    mapping: dict
    config: dict
    _bearer: str = field(default="", repr=False, compare=False)

    @property
    def discovered(self):
        # Admin discovery supplies a bearer in memory. Operator manifests
        # intentionally support peers without a discovery resource.
        return bool(self._bearer)

    def verify_declaration(self, live, *, station=False):
        """Recheck only this method. Siblings can be added or reordered."""
        server = self.info["target_id"] if station and not self.discovered else self.mapping["instance"]
        tools = live.get("tools")
        require(type(live.get("version")) is int and live["version"] == 1
                and live.get("server") == server
                and live.get("execution") == self.mapping["execution"]
                and isinstance(tools, list) and 0 < len(tools) <= 100
                and all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools)
                and len({t["name"] for t in tools}) == len(tools), 409, "contract_changed")
        method = next((t for t in tools if t["name"] == self.info["tool"]), None)
        require(method and _digest(method) == _digest(self.mapping["tool"]), 409, "contract_changed")

    def credential(self):
        name = self.mapping["token_name"]
        token = os.getenv(name) if name else self._bearer
        require(not name or token, 503, "target_unavailable")
        return token

    def permits(self, scope, device):
        granted = self.config["members"].get(scope[1], [])
        return (not device or self.info["external"]) and ("*" in granted or scope[2] in granted)

    @property
    def accepting(self):
        # Draining a method leaves its original transport, grants and receipt reader intact.
        return not self.config.get("paused", False)

    @property
    def files(self):
        return self.info["files"]

    @property
    def storage_required(self):
        return bool(self.files) or self.info["output"]["contract"] == "artifact-bundle-v1"

    def preserves_publication(self, row, spec):
        """Allow sealed App reads after dropping unused file fields or editing future quotas.

        Restrict to discovered routes, whose revision includes the credential epoch.
        Reconstruct both old hashes. No input lease or submit may use this check.
        """
        if not (self._bearer and not self.mapping["rules"] and row["protected"]
                and row["queue_state"] == "done" and row["execution_state"] == "succeeded"
                and row["publication_state"] == "published" and row["check_state"] == "known"):
            return False
        original = spec["mapping"]
        current = self.mapping["tool"]
        previous = original["tool"]
        old = previous["inputSchema"].get("properties", {})
        new = current["inputSchema"].get("properties", {})
        removed = old.keys() - new.keys()
        if (removed.intersection(previous["inputSchema"].get("required", ()))
                or removed.intersection(spec["request"]["parameters"])):
            return False
        pointers = {"/" + name for name in removed}
        if (not pointers <= {f["pointer"] for f in previous["files"]}
                or any(item["pointer"].split("/", 2)[1] in removed for item in spec["request"]["inputs"])):
            return False
        files = [f for f in previous["files"] if f["pointer"] not in pointers]
        schema = dict(previous["inputSchema"], properties={k: v for k, v in old.items() if k not in removed})
        # A sealed output was produced by its original build. A revision
        # upgrade cannot rebind execution, but it need not hide the sealed
        # reference from the very same authenticated result reader.
        live = current["inputSchema"]
        if live.get("x-tcode-dispatch") == "revision-v1":
            for key in ("x-tcode-dispatch", "x-execution-revision"):
                schema[key] = live[key]
        projected = dict(original, tool=dict(previous, files=files, inputSchema=schema))
        # A new reservation cap can neither rewrite a sealed output nor
        # authorize another input lease. Keep every other mapping field exact.
        if "output_budget" in self.mapping:
            projected["output_budget"] = self.mapping["output_budget"]
        else:
            projected.pop("output_budget", None)
        version = "v1-" + digest(original)[7:]
        contract = digest(dict(profile=PROFILE, target_id=row["target_id"], target_version=version,
                               input_schema=previous["inputSchema"], files=previous["files"], output=previous["output"]))
        return (digest(projected) == digest(self.mapping) and version == row["target_version"]
                and contract == row["contract_digest"])

    def limits(self, explicit):
        limits = self.info["time_limits"]
        for k, v in (explicit or {}).items():
            require(
                v <= limits[k] and k not in self.config.get("fixed_limits", []), 422, "unsupported_capability"
            )
        return {**limits, **(explicit or {})}

    def validate(self, req: Submission):
        info = self.info
        require(
            (info["target_version"], info["contract_digest"], info["output"]["contract"])
            == (req.target_version, req.contract_digest, req.output_contract),
            409,
            "contract_changed",
        )
        if req.parameters.keys() - business_fields(info["input_schema"]).keys():
            raise FieldError(info["input_schema"], "", "工具不接受未声明的参数")
        validate_parameters(info["input_schema"], req.parameters)
        rules = self.mapping["rules"]
        if rules:
            ctx = req.call_context
            require(ctx and ctx.context_revision == info["context_revision"], 409, "contract_changed")
            require(not _errors(info["call_context_schema"], ctx.values))
            require(all(v in self.mapping["variables"][k] for k, v in ctx.values.items()), 403, "forbidden")
            render(rules, ctx.values)
        else:
            require(req.call_context is None)
        require(valid_inputs(self.files, info["input_schema"], req))
        return self.limits(req.time_limits)


class Catalog:
    def __init__(self):
        try:
            path = Path(os.environ[CONFIG]) if os.getenv(CONFIG) else None
            data = _read(path) if path else dict(version=1, queue=100, parallel=4,
                                                  per_user=10, revision="mcp-v1", targets=[])
            require(data["version"] == 1 and type(data["version"]) is int)
            self.queue = _number(data["queue"], 10000)
            self.parallel = _number(data["parallel"], 256)
            self.per_user = _number(data["per_user"], self.queue)
            self.user_parallel = _number(data.get("user_parallel", 1), self.parallel)
            self.policy = data["revision"]
            require(re.fullmatch(KEY, self.policy))
            self._network_overrides = data.get("network_ms", {})
            require(isinstance(self._network_overrides, dict))
            require(self._network_overrides.keys() <= NETWORK.keys())
            for n in self._network_overrides.values():
                _number(n, 30000)
            self.entries = {}
            self.readers = {}
            self.invalid = set()
            require(isinstance(data["targets"], list) and len(data["targets"]) <= MAX_TARGETS)
            for row in data["targets"]:
                name = row["id"]
                require(re.fullmatch(KEY, name) and name not in self.entries and name not in self.invalid)
                try:
                    target = _entry(row, path)
                    self.readers[name] = target
                    if target.config.get("enabled", True) is True:
                        self.entries[name] = target
                    else:
                        self.invalid.add(name)
                except (Rejected, KeyError, TypeError, OSError, ValueError, SchemaError, ValidationError):
                    self.invalid.add(name)
            from .mcp_config import entries, registry
            if source := registry():
                for target in entries(source):
                    name = target.info["target_id"]
                    require(name not in self.readers and name not in self.invalid and len(self.readers) < MAX_TARGETS)
                    self.readers[name] = target
                    if target.config["enabled"]:
                        self.entries[name] = target
                    else:
                        self.invalid.add(name)
            require(path or source)
        except (Rejected, KeyError, TypeError, OSError, ValueError, RecursionError, SchemaError, ValidationError):
            raise Rejected(503, "site_unavailable") from None

    def network_for(self, target):
        # Only new admissions use these defaults. Dispatch reads the accepted snapshot.
        remote = target.mapping["url"].startswith("https://")
        defaults = dict.fromkeys(NETWORK, HTTPS_NETWORK_MS) if remote else NETWORK
        return {**defaults, **self._network_overrides}

    def retired_publication(self, row, spec, scope):
        """Read only a sealed receipt on the original still-authorized service.

        Retired entries have no transport. Resolve a reader for this call only
        via a live sibling on the identical deployment and credential epoch.
        Never put the historical method back in the dispatch catalog.
        """
        key = row["target_id"]
        retired = self.readers.get(key)
        require(retired and retired.config.get("retired") and retired.permits(scope, False),
                409, "contract_changed")
        original = spec["mapping"]
        require(retired.info["tool"] == original["tool"]["name"] and not original["rules"]
                and original["instance"] == retired.info["server"], 409, "contract_changed")
        for sibling in self.entries.values():
            if (not sibling.discovered or not sibling.permits(scope, False)
                    or any(sibling.mapping.get(k) != original.get(k)
                           for k in ("instance", "version", "url", "execution", "rules", "token_name"))):
                continue
            reader = Target(spec["target"], original, dict(retired.config, paused=True), sibling.credential())
            require(reader.preserves_publication(row, spec), 409, "contract_changed")
            return reader
        raise Rejected(409, "contract_changed")

    def get(self, target, scope, device, *, existing=False):
        require(target not in self.invalid, 409, "contract_changed")
        entry = self.entries.get(target)
        require(entry and entry.permits(scope, device), 403, "forbidden")
        require(existing or entry.accepting, 409, "admission_paused")
        return entry
