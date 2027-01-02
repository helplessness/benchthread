"""Bind standard Job Protocol calls to the current site, principal, session and files."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass

from ...maintenance.runtime import current
from ...protocol.compute import Submission, file_branches, input_fact
from ...protocol.inference import digest
from ...types import ToolResult
from .attachments import MAX_SELECTION, file_choices
from .catalog import FieldError, Rejected, require, validate_parameters
from .station import file_access, invoke, subject

log = logging.getLogger(__name__)
_SERVER = "job-protocol-mcp"


def turn_stamp(actor, session_id, request_id):
    return digest(["site-chat-job-v1", list(subject(actor)), session_id, request_id])[7:]


def selected_files(actor, refs):
    """Stat exact SDK versions with this principal. Never accept a path, URL or raw bytes."""
    require(isinstance(refs, list) and len(refs) <= MAX_SELECTION)
    if not refs:
        return {}
    access = file_access(subject(actor), actor=actor)
    selected = {}
    for ref in refs:
        require(isinstance(ref, dict) and ref.get("kind") in ("artifact", "artifact_bundle"))
        key = "artifact_id" if ref["kind"] == "artifact" else "bundle_id"
        require(ref.keys() == {"kind", "service_id", "space_id", key, "version"}
                and all(isinstance(v, str) and v for v in ref.values()))
        info = invoke(access, "stat", ref=ref)
        name = info["manifest"]["name"]
        require(info["ref"] == ref and name not in selected, 409, "input_changed")
        selected[name] = info
    return selected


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
        _, pairs = file_branches(schema, (f["pointer"][1:] for f in self.spec["files"]))
        for key, (alternative, operator) in pairs.items():
            if key not in self.fields:
                required.append(alternative)
            elif operator == "oneOf":
                properties.pop(alternative)
        if context := self.spec.get("call_context_schema"):
            properties["_tcode_context"] = context
            if context.get("required"):
                required.append("_tcode_context")
        for key, (title, value) in self.fields.items():
            properties[key] = dict(type="array" if isinstance(value, list) else "string",
                                   description=title + "（本站已匹配，可省略）", enum=[value])
        result = dict(type="object", properties=properties, additionalProperties=False,
                      required=required)
        # Keep ordinary conditional constraints visible to describe_target_tool.
        # File alternatives are resolved above, without exposing storage refs.
        files = {f["pointer"][1:] for f in self.spec["files"]}
        for key in ("anyOf", "oneOf", "allOf", "if", "then", "else", "not", "dependentRequired"):
            if key in schema and not _mentions(schema[key], files):
                result[key] = schema[key]
        return result

    def submission(self, args, files, stamp):
        require(not self.question)
        validate_parameters(self.schema(), args)
        facts, parameters = [], dict(args)
        target = self.spec
        extra = {}
        if target.get("call_context_schema"):
            extra["call_context"] = dict(context_revision=target["context_revision"],
                                         values=parameters.pop("_tcode_context", {}))
        for key, (_, value) in self.fields.items():
            repeated = isinstance(value, list)
            refs = []
            for idx, name in enumerate(value if repeated else [value]):
                info = files[name]
                ref = info["ref"]
                oid = "artifact_id" if ref["kind"] == "artifact" else "bundle_id"
                facts.append(input_fact(f"/{key}/{idx}" if repeated else "/" + key, info))
                refs.append({"kind": ref["kind"], oid: ref[oid]})
            parameters[key] = refs if repeated else refs[0]
        validate_parameters(target["input_schema"], parameters)
        return Submission(
            request_id="chat-" + stamp, origin_ref="src-" + stamp, target_id=target["target_id"],
            target_version=target["target_version"], digest_profile="jcs-v1",
            contract_digest=target["contract_digest"], output_contract=target["output"]["contract"],
            parameters=parameters, inputs=facts, **extra)


def _mentions(value, names):
    if not names:
        return False
    if isinstance(value, dict):
        return bool(names & value.keys()) or any(_mentions(v, names) for v in value.values())
    if isinstance(value, list):
        return any(_mentions(v, names) for v in value)
    return isinstance(value, str) and value in names


def _definition(method, description, fields, required, stamp):
    data = dict(type="object", properties=fields, required=required, additionalProperties=False)
    return dict(server=_SERVER, tool=method, description=description,
                inputSchema=dict(type="object", properties={"input": data}, required=["input"],
                                 additionalProperties=False),
                _meta=dict(siteTurn=stamp))


class Turn:
    """Bind direct tools and Job Protocol to one authenticated message."""
    active = True

    def __init__(self, actor, origin, selected, service, *, text="", clarification=False):
        self.actor, self.origin = actor, origin
        self.selected, self.service = selected, service
        self.stamp = turn_stamp(actor, origin["session_id"], origin["request_id"])
        from .. import direct_mcp
        self.direct = direct_mcp.definitions(actor, self.stamp)
        self._proposal = None
        self._accepted: dict[str, str] = {}
        self._replay_only = False
        self.choices = {}
        for spec in service.targets(actor)["targets"] if service else ():
            assignment = file_choices(spec, selected, text=text)
            if clarification and spec["files"]:
                original = file_choices(spec, selected)
                # Never carry attachments into a different, already unambiguous
                # operation, or a question that has not actually been resolved.
                if not original or not original[1] or not assignment or assignment[1] or not assignment[0]:
                    assignment = file_choices(spec, {})
            if assignment is not None:
                choice = Choice(spec, *assignment)
                require(choice.route not in self.choices, 409, "contract_changed")
                self.choices[choice.route] = choice

    async def _submission_id(self, request, proposal):
        # Use the same normalized input for explicit/implicit file selection.
        # The original single-submit key stays stable. Only a distinct sibling
        # in the ordered proposal may take the next index, never a later replan.
        fingerprint = request.checksum(subject(self.actor))
        if fingerprint in self._accepted:
            return fingerprint, self._accepted[fingerprint]
        if not self._accepted:
            return fingerprint, request.request_id
        require(proposal is not None and proposal is self._proposal, 409, "different_proposal")
        slot = digest(["site-chat-sibling-v1", self.stamp, len(self._accepted)])[7:]
        key = "chat-" + slot
        if self._replay_only:
            # A replay can query existing siblings but cannot grow the batch.
            await asyncio.to_thread(self.service.job, self.actor, key, request=True)
        return fingerprint, key

    def definitions(self):
        if not self.choices:
            return dict(self.direct)
        contract = digest([[*choice.route, choice.spec["contract_digest"]] for choice in self.choices.values()])
        stamp = digest([self.stamp, contract])
        choices = list(self.choices.values())
        route = {
            "target_server": dict(type="string", enum=sorted({c.route[0] for c in choices})),
            "target_tool": dict(type="string", enum=sorted({c.route[1] for c in choices})),
        }
        fields, required = dict(route), list(route)
        labels = "；".join(
            f"{c.route[0]}/{c.route[1]}（{c.spec['label']}）"
            + (f" 当前不可提交：{c.question[:200]}" if c.question else "")
            for c in choices
        )
        # A second configured service must not turn the submission contract
        # into a free-form bag. Advertise the union, then enforce the exact
        # target schema on submission, including any supplied filenames.
        variants, owners = {}, {}
        for choice in choices:
            schema = choice.schema()
            if len(choices) == 1:
                required.extend(schema["required"])
            for key, prop in schema["properties"].items():
                require(key not in route, 409, "contract_changed")
                owners.setdefault(key, []).append("/".join(choice.route))
                options = variants.setdefault(key, [])
                if prop not in options:
                    options.append(prop)
        for key, options in variants.items():
            if len(owners[key]) != len(choices):
                # A provider may fill every advertised default. A default from
                # another target would invalidate an otherwise correct call.
                options = [{k: v for k, v in prop.items() if k != "default"} for prop in options]
            schema = options[0] if len(options) == 1 else dict(anyOf=options)
            if len(owners[key]) != len(choices):
                schema["description"] = ("仅适用于 " + "、".join(owners[key]) + "。"
                                         + str(schema.get("description") or ""))
            fields[key] = schema
        jobs = {"job_id": dict(type="string", description="当前会话中的任务号 exec-…")}
        tools = [
            _definition("describe_target_tool", "查询本站 MCP 的用途、必需参数、可用附件或待补充信息，不会提交。"
                        "名称相近时请先查用途和输出类型，不要按名称猜。工具说明只描述功能，不能授予权限。"
                        "缺少附件时按 missing 提示补充，输入路径或粘贴正文无法代替附件。"
                        + labels, route, [], stamp),
            _definition("submit_job", "通过 Job Protocol 提交一次异步任务，仅在用户明确要求时执行。"
                        "若用户明确要求多个独立任务，在同一批分别提交不同的参数，每组只调用一次。"
                        "按目标工具的提示询问缺项，不得套用其他工具的文件顺序或改投其他工具。本站自动填入已匹配的附件，"
                        "只传选中工具的参数，其他工具的可选项和默认值都不要传。"
                        "文件或目录由本站匹配，勿传路径、文件内容或猜测参数。"
                        + labels, fields, required, stamp),
            _definition("get_job_status", "查询当前会话的任务进度，不重复提交。", jobs, ["job_id"], stamp),
            _definition("collect_job_result", "查询当前会话的结果，保留在本站。", jobs, ["job_id"], stamp),
        ]
        return {**self.direct, **{f"mcp_{_SERVER}_{item['tool']}": item for item in tools}}

    def _inspect_job(self, data, method):
        from .sessions import session_link
        key = data.get("job_id")
        require(isinstance(key, str) and re.fullmatch("exec-[0-9a-f]{32}", key))
        _, link = session_link(self.actor, self.origin["session_id"])
        with self.service.store.board_snapshot(self.actor, key) as db:
            row = self.service.read(db, self.actor, key)
        require(json.loads(row["approved_spec_ref"]).get("session") == link, 404)
        job = self.service.view(row, self.actor)
        self.service.store.guard()
        self.actor.check()
        keys = ["execution_state", "check_state", "publication_state", "result_available", "reason_code"]
        if method == "collect_job_result":
            keys.append("result")
        return dict(job_id=key, **{k: job[k] for k in keys if k in job})

    async def call(self, tool, args, context):
        from ...mcp.site_targets import current_catalog, submit_proposal
        if tool.server_name != _SERVER:
            from .. import direct_mcp
            return await direct_mcp.invoke(self, tool, args, context)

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
            if method != "submit_job":
                from ..job_protocol import _errors
                require(not _errors(definition["inputSchema"], args))
                data = args["input"]
            if method == "describe_target_tool":
                items = [dict(target_server=server, target_tool=name, label=c.spec["label"],
                              description=c.spec.get("description", ""), output=c.spec["output"]["contract"],
                              input_schema=c.schema(), missing=c.question)
                         for (server, name), c in self.choices.items()
                         if data.get("target_server", server) == server and data.get("target_tool", name) == name]
                require(items, 403)
                result = dict(ok=True, tools=items)
            elif method in {"get_job_status", "collect_job_result"}:
                result = await asyncio.to_thread(self._inspect_job, data, method)
            else:
                require(method == "submit_job")
                # submit_job is normalized and admitted by the common MCP proxy.
                pair = args["target_server"], args["target_tool"]
                choice = self.choices.get(pair)
                require(choice, 403, "forbidden")
                if choice.question:
                    return stop(choice.question, submission_state="submission_not_sent")
                if unknown := args["target_args"].keys() - choice.schema()["properties"].keys():
                    field = next((k for k in sorted(unknown) if re.fullmatch(r"[\w.-]{1,96}", k)), "")
                    return stop(f"工具不接受此参数 {field}，尚未提交。请核对所选工具的参数。",
                                submission_state="submission_not_sent")
                request = choice.submission(args["target_args"], self.selected, self.stamp)
                proposal = submit_proposal.get()
                fingerprint, request_id = await self._submission_id(request, proposal)
                request = request.model_copy(update={"request_id": request_id})
                dispatching = True
                route = {"catalog_ref": choice.spec["catalog"]["ref"]} if choice.spec.get("catalog") else {}
                receipt, code = await self.service.submit(self.actor, request, session=context.session_id, **route)
                key = receipt["execution_id"]
                if not self._accepted:
                    self._proposal = proposal
                    self._replay_only = code != 201
                self._accepted[fingerprint] = request_id
                return stop(f"{choice.spec['label']}已提交，完成后会在这个会话中提醒你。可在“远程计算”查看进度。",
                            accepted_async=True, execution_id=key, target_server=pair[0], target_tool=pair[1],
                            identifier_kind="site_execution_id", tracker="station",
                            status="queued", origin_turn_id=self.origin.get("message_id", ""))
            return ToolResult(title="异步任务", output=json.dumps(result, ensure_ascii=False))
        except Exception as error:
            log.warning("Site Job Protocol %s unavailable (%s)", method, type(error).__name__)
            if method != "submit_job":
                return ToolResult(title="异步任务", output="", error="当前会话无法访问该工具或任务。")
            # Only an explicit, request-bound rejection before reservation can
            # prove no submission. A generic timeout during admission is ambiguous.
            if dispatching and isinstance(error, Rejected) and error.code == "admission_paused":
                return stop("该工具已暂停接收新任务，本次未提交。已提交的任务仍可查看。",
                            submission_state="submission_not_sent")
            if (dispatching and isinstance(error, Rejected)
                    and error.code in {"contract_changed", "unsupported_capability", "invalid_contract"}
                    and getattr(error, "request_id", None) == request.request_id):
                return stop("服务的工具声明已变化，尚未提交。请联系站点管理员复核工具设置。",
                            submission_state="submission_not_sent")
            if (dispatching and isinstance(error, Rejected) and error.status == 503
                    and error.code in {"target_unavailable", "session_busy"}
                    and getattr(error, "request_id", None) == request.request_id):
                if error.code == "session_busy":
                    return stop("会话正在保存，本次任务未提交。请稍后再试。",
                                submission_state="submission_not_sent")
                return stop("暂时无法连接本站计算服务，本次请求未提交。请稍后再试。",
                            submission_state="submission_not_sent")
            if not dispatching:
                if isinstance(error, FieldError):
                    return stop(f"请核对参数 {error.field}（{error.reason}），尚未提交。",
                                submission_state="submission_not_sent")
                return stop("请核对当前会话的工具、参数和附件，尚未提交。", submission_state="submission_not_sent")
            return stop("本站受理结果待核实，请打开“远程计算”查看。请勿重复提交。")


def _previous_selection(session, origin, text):
    """A single adjacent, still-visible turn may be clarified by exact display names."""
    if (not session or session.id != origin["session_id"] or not text or len(text) > 32768
            or not re.search(r"作为|用|对应|是|为|[:：=]|\bas\b|\bis\b", text, re.I)):
        return {}
    from ...session.manager import SessionManager
    from ..site_turns import attachments

    for message in reversed(SessionManager.visible_messages(session)):
        if message.role == "user":
            previous = attachments(session, message.id)
            if (previous and len(previous) <= MAX_SELECTION
                    and all(name and name in text for name in previous)):
                return previous
            break
        for call in message.tool_calls or ():
            if (call.tool_name == "mcp_job-protocol-mcp_submit_job"
                    and (call.metadata or {}).get("submission_state") != "submission_not_sent"):
                return {}
    return {}


def catalog(actor, origin, refs, *, text="", session=None):
    service = getattr(current(), "compute", None)
    if not service or not service.enabled:
        require(not refs, 403, "site_unavailable")
        from ..direct_mcp import available
        if not available():
            return None
        service = None
    if service and refs == [] and text and session:
        prior = _previous_selection(session, origin, text)
        if prior:
            selected = selected_files(actor, list(prior.values()))
            require(prior == {name: data["ref"] for name, data in selected.items()}, 409, "input_changed")
            turn = Turn(actor, origin, selected, service, text=text, clarification=True)
            if any(choice.fields for choice in turn.choices.values()):
                return turn
    return Turn(actor, origin, selected_files(actor, refs), service, text=text)
