"""A reaper, reader and cancel racing on one isolated runner job settle it only once."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tcode_agent.runtime.sandbox.base import SandboxJob, SandboxJobStatus
from tcode_agent.runtime.sandbox.docker_gvisor import DockerGvisorRuntime
from tcode_agent.runtime.sandbox.runner_app import RunnerJobRegistry, _JobObservations


def job():
    return SandboxJob('sbx-test', 'same', 'container', 'fixed',
                      metadata={'execution_id':'run', 'tenant_id':'tenant', 'user_id':'member',
                                'workspace_id':'work', 'started_at':1, 'timeout_seconds':1})


@pytest.mark.parametrize('stopped', ['terminated', 'missing', 'error'])
def test_timeout_keeps_stop_proof_and_does_not_race_reaper(tmp_path, stopped):
    record = job()
    registry = RunnerJobRegistry(tmp_path / 'jobs.json')
    registry.put(record)
    calls = []

    class FakeDocker(DockerGvisorRuntime):
        def __init__(self):
            self.config = SimpleNamespace(docker_binary='not-used')

        async def _communicate(self, argv, timeout):
            assert argv == ['not-used', 'inspect', record.container_id]
            return 0, '[{"State":{"Status":"running"}}]', ''

        async def terminate_job(self, item):
            calls.append(item.sandbox_job_id)
            await asyncio.sleep(0)
            return SandboxJobStatus('sbx-test', 'same', 'container',
                                    status='missing' if stopped == 'missing' else 'terminated',
                                    error='unconfirmed' if stopped == 'error' else '',
                                    metadata={'workspace_finalized':True})

    runtime = FakeDocker()
    observer = _JobObservations(runtime, registry)

    async def run():
        # All three callers start with the original running record.
        return await asyncio.gather(observer(record), observer(record), observer(record, stop=True))

    for status in asyncio.run(run()):
        assert status.status == 'timed_out'
        assert status.metadata['timeout_stop_confirmed'] is (stopped == 'terminated')
    assert calls == ['sbx-test']
    assert not observer.locks
    again = RunnerJobRegistry(registry.path).get(record.sandbox_job_id)
    assert again.metadata['timeout_stop_confirmed'] is (stopped == 'terminated')


@pytest.mark.parametrize('changed', ['container_id','execution_id','workspace_id','tenant_id','user_id'])
def test_changed_claim_never_touches_new_job(tmp_path, changed):
    record = job()
    registry = RunnerJobRegistry(tmp_path / 'jobs.json')
    registry.put(record)
    if changed == 'container_id':
        record.container_id = 'other'
    else:
        record.metadata[changed] = 'other'
    with pytest.raises(HTTPException) as error:
        asyncio.run(_JobObservations(None, registry)(record, stop=True))
    assert error.value.status_code == 404
    assert registry.get('sbx-test').status == 'running'
