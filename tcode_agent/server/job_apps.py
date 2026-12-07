"""Read a completed job's MCP App via its original connection; never dispatch a job."""
import asyncio
import logging

from ..mcp.apps import (grant_resource_ui_metadata, resource_uri_from_metadata,
                        tool_is_visible_to_app, validate_resource_contents)


async def discover(client, name):
    try:
        tools = await asyncio.wait_for(client.list_tools(), timeout=3)
        tool = next((t for t in tools if t.name == name), None)
        uri = resource_uri_from_metadata(getattr(tool, "meta", None), {})
        return {"tool": name, "uri": uri} if uri else None
    except Exception:
        logging.getLogger(__name__).debug("Optional result App discovery unavailable")
        return None


async def access(protocol, data):
    job = protocol.authorized_job(data)
    app = job.get("result_app")
    if not app or job["status"] != "completed" or not all(job["scope"]) or protocol.scope(data) != job["scope"]:
        raise ValueError("结果界面不可用")
    target = job["target"]
    name = target["server"]
    if name.startswith("plugin-"):
        active = protocol.registration(name)
    elif "credential_binding" in target:
        active = protocol.personal_target(target)
    else:
        active = protocol.static_targets().get(name)
    if not active or active["version"] != target["version"]:
        raise ValueError("原任务的服务连接已变化")
    async with protocol.target_client(target, job["context"]) as client:
        tools = {t.name: t for t in await client.list_tools()}
        uri = app["uri"]
        if resource_uri_from_metadata(getattr(tools.get(app["tool"]), "meta", None), {}) != uri:
            raise ValueError("服务不再提供原结果界面")
        execution = target["execution"]
        reserved = {t["name"] for t in target.get("tools", [])} | {job["tool"]["name"], *execution.values()}
        allowed = {n: t for n, t in tools.items() if n not in reserved and
                   resource_uri_from_metadata(t.meta, {}) == uri and tool_is_visible_to_app(t.meta)
                   and t.annotations and t.annotations.readOnlyHint is True
                   and t.annotations.destructiveHint is not True
                   and "job_id" in t.inputSchema.get("properties", {}) and job.get("remote_id")}
        if "call" in data:
            call = data["call"]
            if (call["name"] not in allowed or call["arguments"].get("job_id") != job["remote_id"]
                    or call["arguments"].get("result_id") not in (None, "", job["remote_id"])):
                raise ValueError("该操作不属于此任务的只读结果界面")
            result = await client.call_tool(call["name"], call["arguments"], raise_on_error=False)
            return {"content": [b.model_dump(mode="json", by_alias=True) for b in result.content],
                    **({"structuredContent": result.structured_content} if result.structured_content is not None else {}),
                    **({"_meta": result.meta} if result.meta else {}), "isError": result.is_error}
        contents = validate_resource_contents([r.model_dump(mode="json", by_alias=True)
            for r in await client.read_resource(uri)], uri)
        return {"contents": contents, "resourceMeta": grant_resource_ui_metadata(contents[0].get("_meta", {}).get("ui", {})),
                "tools": [t.model_dump(mode="json", by_alias=True, include={"name","description","inputSchema","annotations"}) for t in allowed.values()],
                "tool_input": {"job_id": job["remote_id"]} if job.get("remote_id") else {},
                "tool_result": job["app_payload"]}
