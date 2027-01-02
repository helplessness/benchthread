from __future__ import annotations

import shutil
import sqlite3

import pytest
from fastapi import HTTPException

from tcode_agent.server import project_files, project_roots


def test_new_repeat_and_other_root(home, desktop):
    with desktop() as (root, owner, control):
        assert owner.user_id.endswith(control.state["instance_id"])
        instance = control.state["instance_id"]
        assert control.state["dispatch_epoch"] == 1
    with desktop() as (_, reopened, second):
        assert reopened == owner
        assert second.state["instance_id"] == instance and second.state["dispatch_epoch"] == 2
    with desktop("other") as (_, foreign, other):
        assert foreign.user_id != owner.user_id and foreign.workspace_id == owner.workspace_id
        assert other.state["dispatch_epoch"] == 1
    print("stable identity, 2 launches, 2 distinct owners")


def test_restore_cannot_resurrect_grants(home, desktop):
    roots = [home / k for k in ("first","next","remove")]
    for directory in roots:
        directory.mkdir()
        (directory / "data.txt").write_text(directory.name)
    with desktop() as (root, scope, ctrl):
        def current():
            return project_roots.inventory(root, scope)
        first = project_roots.attach(root, scope, str(roots[0]), "rw", primary=True)
        second, removed = [project_roots.attach(root, scope, str(x), "rw") for x in roots[1:]]
        assert current()["default_id"] == first["root_id"]
        old = root / ".tcode/workspaces.sqlite3"
        with sqlite3.connect(old) as source, sqlite3.connect(home / "previous") as target:
            source.backup(target)
        source.close()
        target.close()
        initial = current()["revision"]
        project_roots.update(root, scope, "primary", access="ro", expected_version=(1, initial))
        with pytest.raises(HTTPException):
            project_files.publish_bound(root, scope, first, "data.txt", b"stale")
        with pytest.raises(project_roots.ProjectRevisionConflict):
            project_roots.update(root, scope, "primary", access="rw", expected_version=(1, initial))
        project_roots.update(root, scope, second["root_id"], make_default=True)
        project_roots.unlink(root, scope, removed["root_id"])
        final = current()
        assert len(ctrl.actions()) == 6
    shutil.copyfile(home / "previous", old)
    with desktop() as (_, _, _):
        assert current() == final
        assert project_roots.resolve(current(), "data.txt")[0]["grant_id"] == second["grant_id"]
        with pytest.raises(HTTPException):
            project_roots.resolve(current(), "@project/data.txt", write=True)
        with pytest.raises(HTTPException):
            with project_files.opened(removed, "data.txt"):
                pytest.fail("old grant revived")
        assert (roots[0] / "data.txt").read_text() == "first"
        added = project_roots.attach(root, scope, str(roots[2]), "ro")
        assert added["grant_id"] != removed["grant_id"]
        roots[1].rename(home / "changed")
        roots[1].mkdir()
        assert not project_files.available(second)
        print("snapshot replay", initial, "->", final["revision"], "ro/default/unlink, rebind, replacement denied")
