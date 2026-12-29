"""Ownership of a desktop personal MCP binding (ordinary MCPs have no marker)."""
import os


def async_entry(name):
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        return None
    from ..server.managed_job_protocol import read_config
    entry = read_config(os.environ.get("TCODE_DESKTOP_MCP_CONFIG")).get(name)
    return entry if isinstance(entry, dict) and entry.get("personal_artifact_id") and entry.get("invocation_mode") == "async" else None


def async_file_endpoint(name, service_id, owner):
    entry = async_entry(name)
    if entry is None:
        return None
    from ..tools.builtin.artifact_import import _file_endpoint
    key = entry['personal_artifact_id']
    if service_id and service_id != key or not entry.get("enabled", True):
        raise ValueError("异步任务与当前账号的文件绑定不匹配，未传输文件")
    return _file_endpoint(key, owner, required_binding=name)[:3]


def is_personal(entry):
    return "personal_artifact_id" in entry or "personal_artifact_owner" in entry


def allows_owner(entry, tenant_id, user_id):
    return not is_personal(entry) or bool(
        tenant_id and user_id and entry.get("personal_artifact_owner") == [tenant_id, user_id]
    )


def personal_transport_allowed(entry):
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1" or not is_personal(entry):
        return True
    from ..server.desktop_config import personal_mcp_url
    return personal_mcp_url(entry)


def personal_http_transport_options(entry):
    if not is_personal(entry):
        from ..providers.desktop_transport import mcp_client_options
        return mcp_client_options(entry.get("url"))

    import httpx
    from ..artifact_sdk import sdk

    def direct_client(**kwargs):
        return httpx.AsyncClient(**{**kwargs, **sdk().direct_tls(entry["url"]),
                                    "follow_redirects": False, "trust_env": False})

    return {"httpx_client_factory": direct_client}


def allows_workspace(entry):
    if not is_personal(entry):
        return True
    from ..runtime.workspace_registry import plugin_workspace
    from ..workspace_lifecycle import managed_workspace_owner_from_path
    from ..server.state import ServerState

    owner = managed_workspace_owner_from_path(plugin_workspace.get(), server_workdir=ServerState.get_workdir())
    return bool(owner and allows_owner(entry, *owner[:2]))
