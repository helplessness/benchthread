"""Only disposable homes, isolated identities and loopback services."""
from __future__ import annotations

import os
from contextlib import contextmanager

import pytest

from tcode_agent.maintenance.runtime import running
from tcode_agent.server import desktop_grants, desktop_identity, workdirs
from tcode_agent.server.auth import desktop_local_user
from tcode_agent.server.desktop_launcher import configure_environment


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for key in tuple(os.environ):
        if key.startswith(("TCODE_", "AGENT_", "OPENAI_", "ANTHROPIC_", "TMCP_")):
            monkeypatch.delenv(key)
    home = tmp_path.resolve()
    (home / "tmp").mkdir()
    for key, value in {
        "HOME": home, "USERPROFILE": home, "TMPDIR": home / "tmp",
        "TCODE_DESKTOP_TEST_INSTANCE": "1", "TCODE_ENV_FILE": os.devnull,
        "TCODE_DESKTOP_PAUSE_REMOTE_SERVICES": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    return home


@pytest.fixture
def desktop(home):
    @contextmanager
    def start(name="instance", *, workspace="demo", create=True):
        root = home / name
        os.environ.pop("TCODE_CONFIG_ROOT", None)
        configure_environment(home, root, None)
        with running(root, desktop=lambda owner, _: desktop_identity.prepare(owner)) as control:
            actor = desktop_local_user()
            os.environ["TCODE_DEFAULT_USER_ID"] = actor.user_id
            desktop_grants.reconcile(control)
            scope = workdirs.WorkspaceContext(actor.tenant_id, actor.user_id, workspace)
            if create and workdirs.workspace_state(str(root), scope) is None:
                workdirs.create_user_workdir(str(root), workspace, tenant_id=actor.tenant_id, user_id=actor.user_id)
            yield root, scope, control
    return start
