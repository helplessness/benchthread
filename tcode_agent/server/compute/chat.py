"""Bind standard Job Protocol calls to the current site, principal, session and files."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from fastapi import HTTPException

from ...maintenance.runtime import current
from ...protocol.compute import Submission, input_fact
from ...protocol.inference import digest
from ...types import ToolResult
from .catalog import Rejected, require
from .station import file_access, invoke, subject

log = logging.getLogger(__name__)
_SERVER = "job-protocol-mcp"


def turn_stamp(actor, session_id, request_id):
    return digest(["site-chat-job-v1", list(subject(actor)), session_id, request_id])[7:]


def selected_files(actor, refs):
    """Stat exact SDK versions with this principal. Never accept a path, URL or raw bytes."""
    require(isinstance(refs, list) and len(refs) <= 8)
    if not refs:
        return {}
    access = file_access(subject(actor), actor=actor)
    selected = {}
    for ref in refs:
        require(isinstance(ref, dict) and ref.keys() == {
            "kind", "service_id", "space_id", "artifact_id", "version"
        } and ref["kind"] == "artifact" and all(isinstance(v, str) for v in ref.values()))
        info = invoke(access, "stat", ref=ref)
        name = info["manifest"]["name"]
        require(info["ref"] == ref and name not in selected, 409, "input_changed")
        selected[name] = info
    return selected


def file_choices(target, names):
    """Only unambiguous, explicitly described inputs can become a submission."""
    schema = target["input_schema"]
    if target.get("call_context_schema") or not isinstance(schema.get("properties", {}), dict):
        return None
    if not target["files"]:
        return {}, ""
    # Optional slots without a role mapping stay absent, including from the
    # model's schema. Preserve declaration order for the SDK input manifest.
    required = set(schema.get("required", []))
    slots = [f for f in target["files"] if f["pointer"][1:] in required]
    if (not 1 <= len(slots) <= 8 or "oneOf" in schema
            or any(f["kind"] != "file" for f in slots)):
        return None
    choices, titles, formats = {}, {}, {}
    for slot in slots:
        key = slot["pointer"][1:]
        spec = schema["properties"][key]
        extensions = spec.get("x-file-extensions")
        if (not isinstance(extensions, list) or not extensions or spec.get("type") != "object"
                or not all(isinstance(x, str) and re.fullmatch(r"[.][A-Za-z0-9.]+", x) for x in extensions)):
            return None
        titles[key] = str(spec.get("title") or key)[:72]
        formats[key] = "、".join(extensions)
        choices[key] = [name for name in names if name.lower().endswith(tuple(x.lower() for x in extensions))]
    missing = [f"{titles[k]}（{formats[k]}）" for k in choices if not choices[k]]
    if missing:
        return {}, ("还缺" + "、".join(missing) + "。请用附件按钮上传或从本站文件选择，"
                    "再将所需文件一起发送。")
    solutions = []

    def visit(todo, taken):
        if len(solutions) >= 2:
            return
        if not todo:
            solutions.append(taken)
            return
        key, *rest = todo
        for name in choices[key]:
            if name not in taken.values():
                visit(rest, {**taken, key: name})

    visit(sorted(choices, key=lambda key: len(choices[key])), {})
    if len(solutions) != 1 or len(names) != len(choices):
        return {}, "请只选择本次所需的" + "、".join(titles.values()) + "。文件用途不明确，尚未提交。"
    return {key: (titles[key], solutions[0][key]) for key in choices}, ""


@dataclass
class Choice:
    spec: dict
    fields: dict
    question: str

    @property
    def route(self):
        return self.spec.get("server", self.spec["target_id"]), self.spec["tool"]

    def schema(self):
        # The server owns artifact IDs and paths. The model sees only the
        # filenames explicitly selected for this message, plus ordinary fields.
        schema = self.spec["input_schema"]
        properties = {k: v for k, v in schema.get("properties", {}).items()
                      if k not in {f["pointer"][1:] for f in self.spec["files"]}}
        required = [k for k in schema.get("required", []) if k in properties]
        for key, (title, filename) in self.fields.items():
            properties[key] = dict(type="string", description=title + "（本站已匹配，可省略）", enum=[filename])
        return dict(type="object", properties=properties, additionalProperties=False,
                    required=required)

    def submission(self, args, files, stamp):
        from ..job_protocol import _errors
        require(not self.question and not _errors(self.schema(), args))
        facts, parameters = [], dict(args)
        for key, (_, filename) in self.fields.items():
            info = files[filename]
            facts.append(input_fact("/" + key, info))
            parameters[key] = dict(kind="artifact", artifact_id=info["ref"]["artifact_id"])
        target = self.spec
        return Submission(
            request_id="chat-" + stamp, origin_ref="src-" + stamp, target_id=target["target_id"],
            target_version=target["target_version"], digest_profile="jcs-v1",
            contract_digest=target["contract_digest"], output_contract=target["output"]["contract"],
            parameters=parameters, inputs=facts)


def _definition(method, description, fields, required, stamp):
    data = dict(type="object", properties=fields, required=required, additionalProperties=False)
    return dict(server=_SERVER, tool=method, description=description,
                inputSchema=dict(type="object", properties={"input": data}, required=["input"],
                                 additionalProperties=False),
                _meta=dict(siteTurn=stamp))


class Turn:
    """Scope the same four Job Protocol tools to this message, without a second task queue."""
    active = True

    def __init__(self, actor, origin, selected, service):
        self.actor, self.origin = actor, origin
        self.selected, self.service = selected, service
        self.stamp = turn_stamp(actor, origin["session_id"], origin["request_id"])
        self.choices = {}
        for spec in service.targets(actor)["targets"]:
            assignment = file_choices(spec, selected)
            if assignment is not None:
                choice = Choice(spec, *assignment)
                require(choice.route not in self.choices, 409, "contract_changed")
                self.choices[choice.route] = choice

    def definitions(self):
        if not self.choices:
            return {}
        contract = digest([[*choice.route, choice.spec["contract_digest"]] for choice in self.choices.values()])
        stamp = digest([self.stamp, contract])
        choices = list(self.choices.values())
        route = {
            "target_server": dict(type="string", enum=sorted({c.route[0] for c in choices})),
            "target_tool": dict(type="string", enum=sorted({c.route[1] for c in choices})),
        }
        fields, required = dict(route), list(route)
        labels = "；".join(f"{c.route[0]}/{c.route[1]}（{c.spec['label']}）" for c in choices)
        # A second configured service must not turn the submission contract
        # into a free-form bag. Advertise the union, then enforce the exact
        # target schema on submission, including any supplied filenames.
        variants = {}
        for choice in choices:
            schema = choice.schema()
            if len(choices) == 1:
                required.extend(schema["required"])
            for key, prop in schema["properties"].items():
                require(key not in route, 409, "contract_changed")
                options = variants.setdefault(key, [])
                if prop not in options:
                    options.append(prop)
        for key, options in variants.items():
            fields[key] = options[0] if len(options) == 1 else dict(anyOf=options)
        jobs = {"job_id": dict(type="string", description="当前会话中的任务号 exec-…")}
        tools = [
            _definition("describe_target_tool", "查询本站 MCP 的必需参数、可用附件或待补充信息，不会提交。"
                        "缺少附件时按 missing 提示补充，输入路径或粘贴正文无法代替附件。"
                        + labels, route, [], stamp),
            _definition("submit_job", "通过 Job Protocol 提交一次异步任务，仅在用户明确要求时执行。"
                        "先核对工具及参数，缺少必要信息时询问用户。本站自动填入已匹配的附件，"
                        "仅需文件的任务只填 target_server 和 target_tool。不要传路径或文件内容。"
                        + labels, fields, required, stamp),
            _definition("get_job_status", "查询当前会话的任务进度，不重复提交。", jobs, ["job_id"], stamp),
            _definition("collect_job_result", "查询当前会话的结果，保留在本站。", jobs, ["job_id"], stamp),
        ]
        return {f"mcp_{_SERVER}_{item['tool']}": item for item in tools}

    def _inspect_job(self, data, method):
        from .sessions import session_link
        key = data.get("job_id")
        require(isinstance(key, str) and re.fullmatch("exec-[0-9a-f]{32}", key))
        _, link = session_link(self.actor, self.origin["session_id"])
        with self.service.store.open() as db:
            row = self.service.read(db, self.actor, key)
        require(json.loads(row["approved_spec_ref"]).get("session") == link, 404)
        job = self.service.view(row, self.actor)
        keys = ["execution_state", "check_state", "publication_state", "result_available", "reason_code"]
        if method == "collect_job_result":
            keys.append("result")
        return dict(job_id=key, **{k: job[k] for k in keys if k in job})

    async def call(self, tool, args, context):
        from ...mcp.site_targets import current_catalog

        def stop(text, **metadata):
            return ToolResult(title="异步任务", output=text, metadata=dict(should_end_turn=True, **metadata))

        method = tool._tool_name
        dispatching = False
        try:
            definition = self.definitions().get(tool.id)
            require(current_catalog() is self and context.session_id == self.origin["session_id"]
                    and definition and definition["_meta"] == tool._metadata
                    and definition["inputSchema"] == tool._wire_input_schema, 403)
            self.actor.check()
            data = args.get("input", args)
            require(isinstance(data, dict))
            if method == "describe_target_tool":
                items = [dict(target_server=server, target_tool=name, label=c.spec["label"],
                              input_schema=c.schema(), missing=c.question)
                         for (server, name), c in self.choices.items()
                         if data.get("target_server", server) == server and data.get("target_tool", name) == name]
                require(items, 403)
                result = dict(ok=True, tools=items)
            elif method in {"get_job_status", "collect_job_result"}:
                result = self._inspect_job(data, method)
            else:
                require(method == "submit_job")
                # submit_job is normalized and admitted by the common MCP proxy.
                pair = args["target_server"], args["target_tool"]
                choice = self.choices.get(pair)
                require(choice, 403, "forbidden")
                if choice.question:
                    return stop(choice.question, submission_state="submission_not_sent")
                request = choice.submission(args["target_args"], self.selected, self.stamp)
                dispatching = True
                receipt, _ = await self.service.submit(self.actor, request, session=context.session_id)
                key = receipt["execution_id"]
                return stop(f"{choice.spec['label']}已提交，完成后会在这个会话中提醒你。可在“远程计算”查看进度。",
                            accepted_async=True, execution_id=key, target_server=pair[0], target_tool=pair[1],
                            identifier=key, identifier_kind="site_execution_id", tracker="station",
                            status="queued", origin_turn_id=self.origin.get("message_id", ""))
            return ToolResult(title="异步任务", output=json.dumps(result, ensure_ascii=False))
        except Exception as error:
            log.warning("Site Job Protocol %s unavailable (%s)", method, type(error).__name__)
            if method != "submit_job":
                return ToolResult(title="异步任务", output="", error="当前会话无法访问该工具或任务。")
            if not dispatching:
                return stop("请核对当前会话的工具、参数和附件，尚未提交。", submission_state="submission_not_sent")
            return stop("本站受理结果待核实，请打开“远程计算”查看。请勿重复提交。")


def catalog(actor, origin, refs):
    service = getattr(current(), "compute", None)
    if not service or not service.enabled:
        require(not refs, 403, "site_unavailable")
        return None
    return Turn(actor, origin, selected_files(actor, refs), service)
