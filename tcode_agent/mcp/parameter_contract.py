"""Host-only Agent view. Never mutate remote schemas or persisted job payloads."""


def agent_schema(schema):
    if isinstance(schema, list):
        return [agent_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {key: agent_schema(value) for key, value in schema.items()}
    if isinstance(schema.get('properties'), dict):
        removed = {name for name, field in schema['properties'].items()
                   if isinstance(field, dict) and field.get('x-tmcp-source') in {'runtime', 'deployment'}}
        result['properties'] = {key: value for key, value in result['properties'].items() if key not in removed}
        if 'required' in result:
            result['required'] = [name for name in result['required'] if name not in removed]
    return schema if result == schema else result


def contract_summary(schema):
    if not isinstance(schema, dict):
        return ''
    summary = schema.get('x-tmcp-agent-description')
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    # These are existing transport wrappers, not arbitrary business objects.
    for name in ('input_config', 'input', 'payload'):
        child = schema.get('properties', {}).get(name)
        found = contract_summary(child)
        if found:
            return found
    return ''


def workspace_aware(schema):
    if not isinstance(schema, dict):
        return False
    if schema.get('x-tmcp-workspace-aware') is True:
        return True
    return any(workspace_aware(schema.get('properties', {}).get(name))
               for name in ('input_config', 'input', 'payload'))


def business_arguments(arguments, schema, *, context_rules=False, from_alias=False):
    """Resolve a legacy submit envelope only when it cannot be a business field."""
    from ..runtime.job_input import decode_json_object

    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        return arguments
    if schema.get("x-tcode-arguments") == "literal" and not from_alias:
        return arguments
    fields = schema["properties"]
    work = dict(arguments)
    context = work.pop("_tcode_context", None)
    if "arguments" in work and (from_alias or "arguments" not in fields):
        envelope = decode_json_object(work["arguments"])
        outer = {k: v for k, v in work.items() if k != "arguments"}
        if isinstance(envelope, dict) and (from_alias or not outer or outer.keys() <= {"workspace_id"}):
            if outer.keys() & envelope.keys() or "_tcode_context" in envelope:
                raise ValueError("任务外层与工具参数冲突，未提交")
            work = {**envelope, **outer}
    if context is not None and (context_rules or "_tcode_context" in fields):
        work["_tcode_context"] = context
    return work


async def submission_arguments(context, server, tool, arguments, registration, *, from_alias, bound, experiment):
    """Select argument grammar after admission, before any file access."""
    import asyncio
    import os

    from ._proxy import _extract_contract_payload, _target_contract_validation_enabled
    from ._utils import _context_workspace_claims, _normalize_routed_tool_args
    from .dynamic_headers import rules_for
    from .manager_auto import MCPManager
    from .personal_binding import async_entry
    from ..workspace.input_resources import NATIVE_INPUT_FILES, input_file_contract, pin_input_file_contract

    schema = None
    if registration:
        entry = next(t for t in registration["tools"] if t["name"] == tool)
        schema = entry.get("inputSchema")
    elif (not experiment and _target_contract_validation_enabled()
          and ("arguments" in arguments or "_tcode_context" in arguments
               or ((server, tool) not in NATIVE_INPUT_FILES and not input_file_contract(context, server, tool)))):
        # With an unavailable broker, a file cannot be inferred from local names.
        claims = _context_workspace_claims(context) if (
            async_entry(server) or os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL")) else {}
        try:
            async with asyncio.timeout(10):
                if not MCPManager.is_initialized():
                    await MCPManager.initialize()
                response = await MCPManager.call_tool("job-protocol-mcp", "describe_target_tool", {"input": {
                    "target_server": server, "target_tool": tool, "detail": "full", **claims,
                }})
            payload = _extract_contract_payload(response)
            if payload.get("ok") is not True or (
                    payload.get("target_server", server), payload.get("target_tool", tool)) != (server, tool):
                raise ValueError
            schema = payload.get("input_schema")
            if "files" in payload or "files_hash" in payload:
                pin_input_file_contract(context, server, tool, payload)
        except Exception:
            raise ValueError("无法确认所选工具契约，请检查任务网关。未读取文件或提交任务。") from None
    args = arguments if bound else business_arguments(arguments, schema, context_rules=bool(rules_for(server, context)),
                              from_alias=bool(registration and from_alias))
    return args if registration else _normalize_routed_tool_args(args, server, tool)
