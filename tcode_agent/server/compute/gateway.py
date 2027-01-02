"""Supervised Job Protocol. No public listener, background reader or task credential in receipts."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import closing

from ...protocol.inference import canonical, digest
from .. import job_protocol as protocol
from .catalog import require
from .storage import GATEWAY, Store, encoded, station_io

FINAL = {"succeeded", "cancelled", "failed"}


def payload(row, approved):
    request = approved["request"]
    args = dict(request["parameters"])
    for arg in request["inputs"]:
        field, _, index = arg["pointer"][1:].partition("/")
        if index:
            if index == "0":
                args[field] = []
            require(index == str(len(args[field])), 409, "receipt_mismatch")
            args[field].append(arg["ref"])
        else:
            args[field] = arg["ref"]
    rules = approved["mapping"]["rules"]
    context = (
        dict(rules=rules, values=request["call_context"]["values"], target_version=row["target_version"])
        if rules
        else {}
    )
    return dict(
        tenant_id=row["tenant_id"],
        user_id=row["user_id"],
        workspace_id=row["workspace_id"],
        run_id=row["run_id"],
        target_server=row["target_id"],
        target_tool=approved["target"]["tool"],
        arguments=args,
        call_context=context,
        target_version=row["target_version"],
    )


def outcome(fact):
    """Do not make a timeout, pending cancellation, or an untrusted status a terminal fact."""
    if fact.get("submission_state") == "unknown" or fact.get("remote_outcome") == "unknown":
        return "unknown"
    if fact.get("status") in ("publishing", "completed", "done"):
        # Transport success does not override a rejected result or a tool error.
        target = fact.get("target_result")
        if (fact.get("isError") or fact.get("target_is_error") or fact.get("validated", True) is not True
                or fact.get("rejected_artifacts") or fact.get("rejected_artifact_count", 0) != 0
                or (isinstance(target, dict) and target.get("isError"))):
            return "unknown"
    return {
        "cancelled": "cancelled",
        "canceled": "cancelled",
        "terminated": "cancelled",
        "completed": "succeeded",
        "done": "succeeded",
        "failed": "failed",
        "error": "failed",
        "running": "running",
        "processing": "running",
        "queued": "dispatching",
        "pending": "dispatching",
        "publishing": "publishing",
    }.get(fact.get("status"), "unknown")


def public_result(value, *, input_member=None):
    """Only public JSON. A nested input name must match its authorized manifest."""
    require(isinstance(value, dict) and len(canonical(value)) <= 128 * 1024, 502, "invalid_result")

    # A tool supplies application data, never the site's evidence or verification state.
    reserved = {"verified", "verification", "original_verified", "verified_by", "evidence_verified"}

    def safe(x):
        if isinstance(x, dict):
            return all(
                isinstance(k, str) and k.casefold() not in reserved and not re.search(
                    r"(?:token|credential|cookie|password|authorization|secret|workdir|path|url)", k, re.I
                )
                and "/" not in k and safe(k)
                and safe(v)
                for k, v in x.items()
            )
        if isinstance(x, list):
            return all(safe(v) for v in x)
        if isinstance(x, str):
            if re.search(r"(?:\\|work\.[0-9a-f]{32,}|(?:bearer|basic)\s+\S+)", x, re.I):
                return False
            if "/" in x:
                return (input_member is not None and ":" not in x
                        and not {"", ".", ".."}.intersection(x.split("/")) and input_member(x))
            return True
        return True

    require(safe(value), 502, "invalid_result")
    return value


def verify_methods(mapping, tools):
    """Validate every declared operation against the server's current tool envelope."""
    entries = {tool.name: tool for tool in tools}
    require(len(entries) == len(tools), 422, "invalid_contract")
    operations = {k: v for k, v in mapping["execution"].items() if k != "mode"}
    require(len(set(operations.values())) == len(operations), 422, "invalid_contract")
    for method, name in operations.items():
        item = entries.get(name)
        require(item, 422, "unsupported_capability")
        fields = (
            {"request_id": "string", "tool": "string", "arguments": "object"}
            if method == "submitTool"
            else {"request_id": "string"}
            if method == "lookupTool"
            else {"job_id": "string"}
        )
        schema = item.inputSchema
        require(
            isinstance(schema, dict)
            and schema.get("type") == "object"
            and isinstance(schema.get("properties"), dict)
            and set(schema.get("required", [])) <= fields.keys()
            and all(schema["properties"].get(field, {}).get("type") == kind for field, kind in fields.items()),
            422,
            "invalid_contract",
        )


class Gateway(protocol.JobProtocol):
    """Use the existing jobs store and submission ID. Only the owner of prepared→intent can call submitTool."""

    def __init__(self, control, new):
        path = control.root / GATEWAY
        if new:
            require(path.resolve() == path, 503, "recovery_required")
            if path.exists():
                # A normal installation may already have the ordinary gateway.
                # Accept an intact v1 DB only, never reconstruct missing managed records.
                require(path.stat().st_nlink == 1, 503, "recovery_required")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                    require(
                        {"jobs", "targets"} <= tables
                        and "compute_proof" not in tables
                        and not db.execute(
                            "SELECT 1 FROM jobs WHERE json_extract(data,'$.managed')=1 LIMIT 1"
                        ).fetchone(),
                        503,
                        "recovery_required",
                    )
            path.parent.mkdir(mode=0o700, exist_ok=True)
            super().__init__(path.parent)
        else:
            self.path = path
        self.store = Store(control, "gateway", path, new)
        self.instance = control.state["instance_id"]

    def reference(self, row, approved):
        data = payload(row, approved)
        old = protocol._digest(
            [data[k] for k in ("target_server", "target_tool", "arguments", "call_context", "target_version")]
        )
        return dict(
            instance_id=self.instance,
            job_id=self.submission_id(data),
            run_id=row["run_id"],
            scope=self.scope(data),
            device=approved["device"],
            request_id=row["request_id"],
            execution_id=row["execution_id"],
            attempt=row["attempt"],
            digest=old,
            request_digest=row["request_digest"],
            contract_digest=row["contract_digest"],
            files_hash=approved["target"]["files_hash"],
            schema_hash=approved["target"]["schema_hash"],
            target_version=row["target_version"],
            service=approved["mapping"]["instance"],
            accepted_ms=row["accepted_ms"],
            limits=approved["limits"],
            spec_digest=digest(approved),
        )

    def lookup_submission(self, ref):
        with self.store.open() as db:
            raw = db.execute("SELECT data FROM jobs WHERE id=?", (ref["job_id"],)).fetchone()
            job = json.loads(raw[0]) if raw else None
            if job is None:
                return None
            self.store.verify(db, ref["job_id"])
            require(job["mapping"] == ref and job["managed"] is True, 409, "receipt_mismatch")
            return job

    def _create(self, ref, now, *, close=None):
        key = ref["job_id"]
        prior = self.lookup_submission(ref)
        if prior:
            return prior
        row = dict(
            managed=True,
            job_id=key,
            process_id=key,
            run_id=ref["run_id"],
            mapping=ref,
            digest=ref["digest"],
            scope=ref["scope"],
            attempt=1,
            revision=1,
            submitted_at=now,
            status="dispatching",
            send_phase="prepared",
            stop_phase="none",
            stop_origin=None,
            remote_id=None,
            started_ms=None,
            run_deadline_ms=None,
        )
        if close:
            row.update(close, send_phase="not_sent")
        with self.store.change(key, "decision" if close else "accept", create=True) as db:
            db.execute("INSERT INTO jobs(id,data) VALUES(?,?)", (key, encoded(row)))
        return row

    async def submit(self, data):
        # The caller holds the private dispatch lease. No request can supply this mapping.
        return await station_io(self._create, data["mapping"], data["now"])

    def confirm_absent(self, ref, now, evidence, origin):
        require(isinstance(evidence, str) and re.fullmatch("sha256:[0-9a-f]{64}", evidence))
        return self._create(
            ref,
            now,
            close=dict(
                status="cancelled" if origin else "failed",
                evidence=evidence,
                stop_origin=origin,
                reason="not_sent",
                ended_ms=now,
            ),
        )

    def update(self, job, *, kind="decision", **updates):
        old = job["revision"]
        updated = {**job, **updates, "revision": old + 1}
        if all(job.get(k) == v for k, v in updates.items()):
            return job
        require(job["status"] not in FINAL or job["status"] == updated["status"], 409, "version_conflict")
        with self.store.change(job["job_id"], kind) as db:
            changed = db.execute(
                "UPDATE jobs SET data=? WHERE id=? AND data=?", (encoded(updated), job["job_id"], encoded(job))
            )
            require(changed.rowcount == 1, 409, "version_conflict")
        return updated

    def _connection(self, target, context, timeout, headers=None):
        mapping = target.mapping
        token = target.credential()
        endpoint = dict(
            url=mapping["url"], token=token, headers=headers or {}, dynamic_headers=mapping["rules"]
        )
        return protocol._client(endpoint, context or None, timeout=timeout / 1000, station=True)

    async def invoke(self, target, context, timeout, action, arguments, *, headers=None, before=None):
        """Only Job Protocol sees credentials. A command's response never triggers a second command."""
        require(not target.config.get("retired"), 409, "contract_changed")
        mapping = target.mapping
        budget = timeout / 1000
        async with (
            asyncio.timeout(budget) as deadline,
            self._connection(target, context, timeout, headers) as client,
        ):
            if action in ("describe", "capacity", "submitTool", "cancelTool"):
                verify_methods(mapping, await client.list_tools())
            pin = arguments.get("selection") if action == "describe" else None
            if action == "submitTool" and headers and "X-TCode-Deployment" in headers:
                pin = dict(deployment=headers["X-TCode-Deployment"], pool=headers["X-TCode-Pool"])
            if action == "capacity" or pin:
                from .capacity import snapshot
                target.verify_declaration(await protocol.read_async_declaration(client), station=True)
                report = await snapshot(target, client)
                if action == "capacity":
                    return report
                require(report["accepting"] and all(pin[k] == report[k] for k in ("pool", "deployment")),
                        409, "contract_changed")
            elif action in ("describe", "submitTool") and target.discovered:
                # The submit envelope can stay identical while an upstream
                # changes its actual business schema. Check before send intent.
                target.verify_declaration(await protocol.read_async_declaration(client))
            if action == "describe":
                return target.info
            if before:
                # Discovery is read-only. Never spend the command's budget there,
                # nor start a write after discovery has already timed out.
                now = asyncio.get_running_loop().time()
                if now >= deadline.when():
                    raise TimeoutError
                deadline.reschedule(now + budget)
                await before()
            raw = await client.call_tool(mapping["execution"][action], arguments, raise_on_error=False)
            return protocol._unwrap(raw)

    async def view_result(self, target, context, remote, bundle, request):
        """Discover or read an existing result. Never re-enter dispatch or take a write lease."""
        from ...mcp.apps import resource_uri_from_metadata
        from ..job_apps import read

        execution = target.mapping["execution"]
        name = execution["resultTool"]
        remote_https = target.mapping.get("url", "").startswith("https://")
        if request.probe:
            # Discovery must finish within the browser's 10 s probe window.
            timeout = 8500 if remote_https else 3500
        elif remote_https and request.call is None and request.resource_uri:
            # One deadline includes the TLS setup, tools/list and the bundled
            # viewer document. Leave 5 s for delivery within readJobApp's 45 s.
            timeout = 40000
        else:
            timeout = 25000
        async with asyncio.timeout(timeout / 1000), self._connection(target, context, timeout) as client:
            listing = await client.list_tools()
            verify_methods(target.mapping, listing)
            tools = {item.name: item for item in listing}
            uri = resource_uri_from_metadata(tools[name].meta, {})
            if request.probe:
                if not uri:
                    return {"block": None}
                return {"block": dict(type="mcp_app", session_id=request.session_id,
                                       server_name=target.info["target_id"], tool_name=name, resource_uri=uri,
                                       async_task=request.identifier, fallback="交互结果暂不可用")}
            require(uri and request.resource_uri == uri, 409, "contract_changed")
            result = dict(job_id=remote, output_bundle={k: bundle[k] for k in ("kind", "service_id", "bundle_id")})
            return await read(client, tools, dict(tool=name, uri=uri), remote,
                              {target.info["tool"], *execution.values()},
                              dict(content=[], structuredContent=result),
                              request.call.model_dump() if request.call else None, station=True)
