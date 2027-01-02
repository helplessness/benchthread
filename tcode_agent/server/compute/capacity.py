"""Opt-in station heartbeats. No caller credentials, arguments or job data."""
import asyncio
import logging
import time

from pydantic import Field

from ...protocol.inference import SHA, Strict, decode
from .. import external_provider, resource_access, site_metering
from .catalog import Catalog, require


class Capacity(Strict):
    version: int = Field(ge=1, le=1)
    server: str = Field(min_length=1, max_length=128)
    deployment: str = Field(pattern=SHA)
    pool: str = Field(pattern=SHA)
    slots: int = Field(ge=1, le=10000)
    running: int = Field(ge=0, le=10000)
    queued: int = Field(ge=0, le=10**9)
    accepting: bool


async def snapshot(target, client):
    parts = await client.read_resource("tcode://async-target/capacity/v1")
    require(len(parts) == 1 and 0 < len(getattr(parts[0], "text", "").encode()) <= 4096,
            409, "contract_changed")
    data = Capacity.model_validate(decode(parts[0].text))
    expected = target.mapping["instance"] if target.discovered else target.info["target_id"]
    require(data.server == expected and data.running <= data.slots, 409, "contract_changed")
    return data.model_dump(exclude={"server", "version"})


def describe(target):
    info = target.info
    binding = resource_access.binding("compute", info)
    binding.pop("kind")
    return dict(binding, profile=dict(files=len(info["files"]), output=info["output"]["contract"],
                cancel="cancel" in info["actions"], **info["time_limits"]))


async def report(dispatcher, gate, catalog, target, source):
    async with gate:
        if not dispatcher.enabled or not target.credential() or target.mapping["rules"]:
            return
        observed = time.time_ns() // 1_000_000
        data = await dispatcher.gateway.invoke(target, {}, min(6000, catalog.network_for(target)["query"]),
                                               "capacity", {})
        data["accepting"] &= target.accepting and not dispatcher.paused
        await asyncio.to_thread(source.request, "compute/capacity", observed_ms=observed,
                                **describe(target), **data)


async def publish(dispatcher):
    gate = asyncio.Semaphore(4)
    log = logging.getLogger(__name__)
    while dispatcher.enabled and resource_access.managed_compute() and site_metering.enabled():
        try:
            source = await asyncio.to_thread(external_provider.provider)
            rules = await asyncio.to_thread(resource_access.policy)
            catalog = await asyncio.to_thread(Catalog)
            if source:
                results = await asyncio.gather(*(report(dispatcher, gate, catalog, target, source)
                    for name, target in catalog.entries.items() if name in rules["targets"]),
                    return_exceptions=True)
                errors = [type(err).__name__ for err in results if isinstance(err, Exception)]
                if errors:
                    log.warning("Capacity unavailable for %d target(s) (%s)", len(errors), errors[0])
        except Exception as exc:
            # A missing heartbeat expires. Keep the independent receipt outbox running.
            log.warning("Capacity reporter unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(8)
