import asyncio
from threading import Event
from unittest.mock import AsyncMock

import pytest

from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.plugins.base import PluginInfo
from tcode_agent.plugins.manager import PluginManager
from tcode_agent.plugins.registry import LoadedPlugin, PluginRegistry
from tcode_agent.runtime.workspace_registry import plugin_workspace, registry_workspace


@pytest.mark.parametrize("cancel_unload", [False, True])
def test_sync_health_times_out_once_and_unload_waits_for_callback(tmp_path, monkeypatch, cancel_unload):
    manager = PluginManager(str(tmp_path))
    monkeypatch.setattr(manager, "HEALTH_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(MCPManager, "unregister_servers_by_source", AsyncMock())
    calls = []
    stopped = []
    release = Event()

    async def run():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def health():
            calls.append(plugin_workspace.get())
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)
            return True

        plugin = LoadedPlugin(
            name="fixture", source="fixture", info=PluginInfo("fixture", "1.0.0", ""),
            instance_id="fixture-instance", health_handler=health, shutdown_handler=stopped.append,
        )
        with registry_workspace(manager.workdir):
            PluginRegistry.register(plugin)
        try:
            first = asyncio.create_task(manager.refresh_plugin_health("fixture"))
            await asyncio.wait_for(entered.wait(), 1)
            second = await manager.refresh_plugin_health("fixture")
            assert (await first)["health"]["status"] == "unhealthy"
            assert second["health"]["status"] == "unhealthy"
            assert "timed out" in second["health"]["summary"]
            assert calls == [manager.workdir]
            unload = asyncio.create_task(manager.unload_plugin("fixture"))
            await asyncio.sleep(0)
            assert not unload.done() and not stopped
            if cancel_unload:
                unload.cancel()
                await asyncio.sleep(0)
                assert not unload.done() and not stopped
            release.set()
            if cancel_unload:
                with pytest.raises(BaseExceptionGroup) as error:
                    await unload
                assert any(isinstance(exc, asyncio.CancelledError) for exc in error.value.exceptions)
            else:
                assert await unload
            assert stopped == ["unload"]
            assert not manager._sync_health_checks
        finally:
            release.set()

    asyncio.run(run())


def test_async_health_timeout_still_cancels_callback(tmp_path, monkeypatch):
    manager = PluginManager(str(tmp_path))
    monkeypatch.setattr(manager, "HEALTH_TIMEOUT_SECONDS", 0.02)
    final = []

    async def health():
        try:
            await asyncio.sleep(1)
        finally:
            final.append("cancelled")

    result = asyncio.run(manager._check_health_handler(health, instance_key="fixture"))
    assert result.status.value == "unhealthy"
    assert final == ["cancelled"]
