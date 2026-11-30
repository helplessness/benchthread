import asyncio
import pytest
from contextlib import closing
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.write import WriteTool
from tcode_agent.workspace.write_receipt import direct_changes


@pytest.mark.parametrize("legacy", [False, True])
def test_case_alias_across_sessions_survives_replace(tmp_path, monkeypatch, legacy):
    import os
    import sys
    from tcode_agent.workspace.write_receipt import _path_hash, _save, database
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    a, b = ("t","u","w","first"), ("t","u","w","second")
    first, second = tmp_path / "Notes.txt", tmp_path / "notes.txt"
    first.write_bytes(b"x")
    same = second.exists() and second.samefile(first)
    if legacy and sys.platform != "darwin":
        pytest.skip("legacy APFS receipts")
    _save(a, tmp_path, first.name, None, b"x", "")
    old = direct_changes(a, tmp_path)[0]["receipt"]
    token = direct_changes(a, tmp_path, receipt=old)["confirmation"]
    replacement = tmp_path / "tmp"
    replacement.write_bytes(b"x")
    # Replace via the original spelling, as native publishers do. Record via the alias.
    os.replace(replacement, first if same else second)
    _save(b, tmp_path, second.name, None, b"x", "")
    if legacy:
        with closing(database()) as db, db:
            for p in (first, second):
                db.execute("UPDATE writes SET target_key=? WHERE path=?", (_path_hash(p), p.name))
    assert direct_changes(a, tmp_path, receipt=old)["conflict"] is same
    if same:
        with pytest.raises(ValueError, match="已变化"):
            direct_changes(a, tmp_path, receipt=old, confirmation=token)
    else:
        direct_changes(a, tmp_path, receipt=old, confirmation=token)
    assert second.read_bytes() == b"x"


def test_read_only_undo_does_not_hold_up_writes(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from tcode_agent.workspace.write_receipt import _save, database, workspace_mutation_lock
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    owner = ("t","u","w","s")
    (tmp_path / "edit").write_bytes(b"x")
    _save(owner, tmp_path, "edit", None, b"x", "")
    def read():
        [row] = direct_changes(owner, tmp_path)
        return direct_changes(owner, tmp_path, receipt=row["receipt"])
    with ThreadPoolExecutor(max_workers=1) as pool, workspace_mutation_lock, closing(database()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert not pool.submit(read).result(timeout=3)["conflict"]


def test_old_preview_cannot_undo_another_write_with_identical_content(tmp_path, monkeypatch):
    from tcode_agent.workspace.write_receipt import _save
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    owner = ("t","u","w","s")
    def create(name):
        (tmp_path/name).write_bytes(b"same")
        _save(owner,tmp_path,name,None,b"same","")
        return direct_changes(owner,tmp_path)[0]["receipt"]
    first = create("a.txt")
    token = direct_changes(owner,tmp_path,receipt=first)["confirmation"]
    direct_changes(owner,tmp_path,receipt=first,confirmation=token)
    other = create("b.txt")
    assert first != other
    for n in (first,other):
        with pytest.raises(ValueError):
            direct_changes(owner,tmp_path,receipt=n,confirmation=token)
    assert (tmp_path/"b.txt").read_bytes() == b"same"


def test_newer_other_session_blocks_undo_even_if_content_matches(tmp_path, monkeypatch):
    from tcode_agent.workspace.write_receipt import _save
    monkeypatch.setenv("TCODE_WORKDIR",str(tmp_path))
    a,b=("t","alice","w","first"),("t","alice","w","second")
    target = tmp_path/"shared.txt"
    target.write_bytes(b"one")
    _save(a,tmp_path,target.name,None,b"one","")
    old = direct_changes(a,tmp_path)[0]["receipt"]
    token = direct_changes(a,tmp_path,receipt=old)["confirmation"]
    _save(b,tmp_path,target.name,b"one",b"two","")
    _save(b,tmp_path,target.name,b"two",b"one","")
    assert direct_changes(a,tmp_path,receipt=old)["conflict"]
    with pytest.raises(ValueError):
        direct_changes(a,tmp_path,receipt=old,confirmation=token)
    assert target.read_bytes()==b"one" and len(direct_changes(a,tmp_path))==1


def test_old_store_migration_account_quota_and_workspace_purge(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from tcode_agent.workspace.write_receipt import _save, _db_path, purge_workspace_receipts
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    a,b=('t','alice','w','s'),('t','bob','w','s')
    _db_path().parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(_db_path())) as db, db:
        db.execute("CREATE TABLE writes(id INTEGER PRIMARY KEY, tenant,user,workspace,session,root,path,before,after,grant_id)")
        db.execute("INSERT INTO writes VALUES(41,?,?,?,?,?,?,?,?,?)",(*a,str(tmp_path),'old',None,'hash',''))
    for i in range(257):
        _save(b,tmp_path,str(i),None,b"x","")
    assert direct_changes(a,tmp_path)[0]["receipt"] == 41
    assert len(direct_changes(b,tmp_path)) == 256
    purge_workspace_receipts(SimpleNamespace(tenant_id='t',user_id='bob',workspace_id='w'))
    assert not direct_changes(b,tmp_path) and direct_changes(a,tmp_path)


@pytest.mark.parametrize("cleanup", ["purge", "quota"])
def test_forgetting_history_is_not_undo(tmp_path, monkeypatch, cleanup):
    from types import SimpleNamespace
    from tcode_agent.workspace.write_receipt import _save, purge_workspace_receipts
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    a, b = ("t","alice","A","a"), ("t","bob","B","b")
    (tmp_path/"report").write_bytes(b"same")
    (tmp_path/"keep").write_bytes(b"x")
    _save(a,tmp_path,"report",None,b"same","")
    n = direct_changes(a,tmp_path)[0]["receipt"]
    token = direct_changes(a,tmp_path,receipt=n)["confirmation"]
    _save(a,tmp_path,"keep",None,b"x","")
    _save(b,tmp_path,"report",b"other",b"same","")
    if cleanup == "purge":
        purge_workspace_receipts(SimpleNamespace(tenant_id="t", user_id="bob", workspace_id="B"))
    else:
        for i in range(256):
            _save(b,tmp_path,"keep",str(i).encode(),b"x","")
    assert direct_changes(a,tmp_path,receipt=n)["conflict"]
    with pytest.raises(ValueError):
        direct_changes(a,tmp_path,receipt=n,confirmation=token)
    if cleanup == "purge":
        other = direct_changes(a,tmp_path)[0]["receipt"]
        assert not direct_changes(a,tmp_path,receipt=other)["conflict"]


def test_confirmed_undo_preserves_concurrent_editor_save(tmp_path, monkeypatch):
    import os
    from tcode_agent.workspace.write_receipt import _save
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    owner, target = ("t","u","w","s"), tmp_path/"report"
    target.write_bytes(b"same")
    _save(owner,tmp_path,target.name,b"previous",b"same","")
    n = direct_changes(owner,tmp_path)[0]["receipt"]
    token = direct_changes(owner,tmp_path,receipt=n)["confirmation"]
    replace = os.replace
    def save_at_publish(src, dst):
        target.write_bytes(b"editor")
        replace(src, dst)
    monkeypatch.setattr(os, "replace", save_at_publish)
    with pytest.raises(ValueError, match="保留"):
        direct_changes(owner,tmp_path,receipt=n,confirmation=token)
    assert target.read_bytes() == b"editor"
    assert direct_changes(owner,tmp_path)[0]["receipt"] == n


def test_real_undo_still_allows_previous_edit(tmp_path, monkeypatch):
    from tcode_agent.workspace.write_receipt import _save
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    owner, target = ("t","u","w","s"), tmp_path/"notes"
    for before, after in [(b"original", b"first"), (b"first", b"second")]:
        target.write_bytes(after)
        _save(owner, tmp_path, target.name, before, after, "")
    for expected in (b"first", b"original"):
        n = direct_changes(owner,tmp_path)[0]["receipt"]
        preview = direct_changes(owner,tmp_path,receipt=n)
        assert not preview["conflict"]
        direct_changes(owner,tmp_path,receipt=n,confirmation=preview["confirmation"])
        assert target.read_bytes() == expected


def test_undo_real_tool_write_only_for_owner_and_unmodified_version(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setattr("tcode_agent.runtime.sandbox.base.file_isolation_enabled", lambda: False)
    owner = ("tenant", "user", "workspace", "session")
    context = ToolContext("session", "msg", "build", None, extra=dict(
        tenant_id="tenant", user_id="user", workspace_id="workspace", workdir=str(root)))
    file = root / "notes.txt"
    file.write_bytes(b"kept\r\n")
    result = asyncio.run(WriteTool().execute({"filePath":"notes.txt","content":"agent edit"}, context))
    assert not result.error
    [record] = direct_changes(owner, root)
    assert not direct_changes(("tenant","other","workspace","session"), root)
    args = dict(receipt=record["receipt"])
    preview = direct_changes(owner, root, **args)
    assert not preview["conflict"]
    assert "-agent edit\n\\ 文件末尾无换行\n+kept\r\n" in preview["diff"]
    file.write_text("later manual change")
    with pytest.raises(ValueError):
        direct_changes(owner, root, **args, confirmation=preview["confirmation"])
    assert file.read_text() == "later manual change"
    file.write_text("agent edit")
    direct_changes(owner, root, **args, confirmation=preview["confirmation"])
    assert file.read_bytes() == b"kept\r\n" and not direct_changes(owner, root)


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="requires native seatbelt")
def test_native_project_undo_keeps_binding(tmp_path, monkeypatch):
    from tcode_agent.server import project_roots, workdirs
    from tcode_agent.runtime.sandbox.macos_native import probe
    assert probe(), "real macOS isolation preflight failed"
    monkeypatch.setenv("TCODE_DESKTOP_NATIVE_READY", "1")
    runtime = str(tmp_path / "runtime")
    for key, value in {"TCODE_WORKDIR": runtime, "TCODE_WORKSPACE_STATE_DB": str(tmp_path / "db"),
                       "TCODE_USER_WORKDIRS_ROOT": runtime + "/workdirs", "TCODE_DESKTOP_MANAGED": "1"}.items():
        monkeypatch.setenv(key, value)
    owner = workdirs.WorkspaceContext("tenant", "alice", "undo")
    workdirs.create_user_workdir(runtime, "undo", tenant_id="tenant", user_id="alice")
    managed = workdirs.resolve_user_workdir_path(runtime, "undo", tenant_id="tenant", user_id="alice")
    project = tmp_path / "project"
    project.mkdir()
    file = project / "notes.txt"
    file.write_text("original")
    project_roots.attach(runtime, owner, str(project), "rw", primary=True)
    ctx = ToolContext("session", "msg", "build", None, extra={
        "tenant_id":"tenant","user_id":"alice","workspace_id":"undo","workdir":str(managed)})
    result = asyncio.run(WriteTool().execute({"filePath":"notes.txt","content":"native edit"}, ctx))
    assert not result.error and file.read_text() == "native edit", result
    def changes(**kw):
        return direct_changes(("tenant","alice","undo","session"), managed, desktop_scope=owner, **kw)
    [row] = changes()
    preview = changes(receipt=row["receipt"])
    assert not preview["conflict"] and "original" in preview["diff"]
    changes(receipt=row["receipt"], confirmation=preview["confirmation"])
    assert file.read_text() == "original"
    result = asyncio.run(WriteTool().execute({"filePath":"notes.txt","content":"second"}, ctx))
    assert not result.error
    [row] = changes()
    preview = changes(receipt=row["receipt"])
    # A preview no longer holds the mutation lock across its diff. A grant
    # revoked while generating it must prevent returning that diff.
    from tcode_agent.workspace import write_receipt
    original_diff = write_receipt.preview_diff
    def revoke_during_preview(*args):
        project_roots.update(runtime, owner, "primary", access="ro")
        return original_diff(*args)
    monkeypatch.setattr(write_receipt, "preview_diff", revoke_during_preview)
    with pytest.raises(ValueError, match="授权已变化"):
        changes(receipt=row["receipt"])
    assert changes() == []
    with pytest.raises(ValueError):
        changes(receipt=row["receipt"], confirmation=preview["confirmation"])
    assert file.read_text() == "second"
