"""Synthetic private binding. No process, credentials or external network in this transport."""
from unittest.mock import AsyncMock


def install(root, tenant, uid, workspace="lab"):
    from tcode_agent.server import feishu_api
    from tcode_agent.server.feishu_runtime import Binding, FeishuConfig, FeishuService, LarkCLI, Store
    scope = dict(tenant_id=tenant, user_id=uid, workspace_id=workspace)
    m = feishu_api.Manager(root / "test-connector")
    owner = feishu_api.owner_key(tenant, uid)
    data = dict(scope, app_id="cli_offline", bot_id="ou_bot", sender="ou_isolated", profile="test",
                generation="generation", enabled=True, chats=[])
    m.save(owner, data)
    transport = LarkCLI("offline-never-execute")
    transport.command = AsyncMock(return_value={"message_id": "om_isolated"})
    cfg = FeishuConfig(app_id=data["app_id"], bot_id=data["bot_id"], users={data["sender"]: Binding(**scope)})
    service = FeishuService(cfg, Store(root / "notifications.sqlite"), transport=transport)
    service.namespace = "generation:"
    service.diagnostic_scope = m.scope(data)
    m.services[owner] = service
    return m, owner, data, transport.command
