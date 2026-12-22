"""Public, offline C13 fixtures. No agents, uploads, or inference."""
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request, Response

from tcode_agent.server.auth import CurrentUserContext
from tcode_agent.server.desktop_drafts import Draft, _hash, claim, desktop_drafts
from tcode_agent.server.desktop_launcher import DesktopGate
from tcode_agent.session.store_sqlite import SessionSQLiteStore as Store


def seed(root, owner, sid="same", messages=()):
    path = root / "workdirs" / owner.tenant_id / owner.user_id / owner.workspace_id
    return Store.upsert(dict(id=sid, workdir=str(path), parent_id="same" if sid == "child" else "",
                             metadata={"workspace_generation": 1, "side_question": sid == "child"},
                             workspace_id=owner.workspace_id, tenant_id=owner.tenant_id,
                             user_id=owner.user_id, messages=list(messages)), str(root))


def page(owner, port=17325, token=None):
    user = CurrentUserContext(owner.user_id, owner.tenant_id, "", "本机工作区", "owner")
    gate = DesktopGate(None, token=token or uuid4().hex, port=port, local_user=user)
    return Request({"type": "http", "state": {"desktop_gate": gate, "current_user": user}, "headers": [
        (b"origin", gate.origin.encode()),
        (b"x-tcode-desktop-window", _hash("desktop-editor:" + gate.token).encode())
    ]})


def read(request, workspace="demo", sid="same", draft_id=""):
    response = Response()
    doc = desktop_drafts(request, Draft(workspace_id=workspace, session_id=sid, draft_id=draft_id), response)
    assert response.headers["cache-control"] == "no-store"
    return doc


def change(request, doc, action, **kwargs):
    args = {k: doc[k] for k in ("workspace_id", "session_id", "draft_id", "generation", "context")}
    args.update(operation_id=uuid4().hex, expected_revision=doc["revision"], action=action)
    args.update(kwargs)
    return desktop_drafts(request, Draft(**args), Response())


def test_private_edit_and_replay(desktop):
    with desktop() as (root, owner, _):
        seed(root, owner)
        request = page(owner)
        doc = read(request)
        op = uuid4().hex
        saved = change(request, doc, "save", text="私有文字", operation_id=op)
        assert change(request, doc, "save", text="私有文字", operation_id=op) == saved
        assert change(request, doc, "decision", operation_id=op) == saved
        for params in [dict(operation_id=op, text="不同"), dict(text="冲突"), dict(generation=22)]:
            with pytest.raises(HTTPException):
                change(request, doc, "save", **params)
        drafts = [change(request, read(request, sid=""), "save", text=t)["draft_id"] for t in ["一", "二"]]
        assert len(set(drafts)) == 2
        wrong = page(owner)
        wrong.scope["headers"].pop()
        with pytest.raises(HTTPException, match="desktop_window_required"):
            read(wrong)
        assert read(request)["text"] == "私有文字"
    with desktop() as (root, owner, _):
        other = page(owner, 17326)
        assert read(other)["text"] == "私有文字"
        assert set(read(other)["drafts"]) == set(drafts)
        assert [read(other, sid="", draft_id=i)["text"] for i in drafts] == ["一", "二"]
        with pytest.raises(HTTPException, match="draft_context_changed"):
            change(other, saved, "clear")
        change(other, read(other), "clear")
        with closing(Store._connect(str(root))) as db:
            assert not db.execute("SELECT 1 FROM messages").fetchall()
            assert not db.execute("SELECT 1 FROM message_search_chunks").fetchall()
            assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
    with desktop("another") as (root, owner, _):
        seed(root, owner)
        other = page(owner)
        assert not read(other)["text"] and not read(other)["drafts"]
    with desktop() as (_, owner, _):
        assert not read(page(owner))["text"]


@pytest.mark.parametrize("kind", ["chat", "side"])
def test_commit_witness_and_late_ack(desktop, kind):
    rid = uuid4().hex
    action = dict(kind=kind, request_id=rid)
    with desktop() as (root, owner, _):
        seed(root, owner)
        request = page(owner)
        did = "side.new" if kind == "side" else ""
        if did:
            seed(root, owner, "child")
            with pytest.raises(HTTPException):
                read(request, draft_id="side.unknown")
        saved = change(request, read(request, draft_id=did), "save", text="same")
        pending = change(request, saved, "prepare", text="same", digest=_hash("same + ref"), **action)
        assert not pending["text"] and pending["pending"][0]["text"] == "same"
        assert saved["revision"] == pending["pending"][0]["revision"]
        finish = dict(expected_revision=saved["revision"], **action)
        with pytest.raises(HTTPException):
            claim(request, owner, "same", rid, saved["context"], "different", kind)
        target = "child" if kind == "side" else "same"
        mid = claim(request, owner, "same", rid, saved["context"], "same + ref", kind, target)
        with pytest.raises(HTTPException, match="draft_not_reserved"):
            claim(request, owner, "same", rid, saved["context"], "same + ref", kind, target)
        with pytest.raises(HTTPException, match="receipt_unknown"):
            change(request, pending, "unsent", **finish)
        seed(root, owner, target, [{"id": mid, "role": "assistant", "content": "same + ref"}])
        with pytest.raises(HTTPException, match="receipt_unknown"):
            change(request, pending, "confirm", **finish)
        user = {"id": mid, "role": "user", "content": "same + ref"}
        with closing(Store._connect(str(root))) as db:
            db.execute("BEGIN IMMEDIATE")
            Store._upsert_locked(db, dict(id=target, workspace_id=owner.workspace_id,
                                tenant_id=owner.tenant_id, user_id=owner.user_id, messages=[user]),
                                storage_workdir=str(root))
            db.rollback()
        with pytest.raises(HTTPException, match="receipt_unknown"):
            change(request, pending, "confirm", **finish)
        seed(root, owner, target, [user])
        interim = change(request, pending, "save", text="changed")
        latest = change(request, interim, "save", text="same")
        # No ack. A restart must not discard the pending text or send it again.
    with desktop() as (root, owner, _):
        new = page(owner, 17327)
        restored = read(new, draft_id=did)
        assert restored["pending"][0]["text"] == restored["text"] == "same"
        done = change(new, restored, "confirm", **finish)
        assert not done["pending"] and done["text"] == "same" and latest["revision"] == done["revision"]
        assert change(new, done, "confirm", **finish) == done
        with closing(Store._connect(str(root))) as db:
            assert db.execute("SELECT count(*) FROM messages WHERE role='user'").fetchone()[0] == 1
        print(kind, "assistant and rollback refused; 1 persisted request; revisions",
              saved["revision"], "->", done["revision"], "pending", len(done["pending"]))


def test_explicit_unsent_fences_late_connection(desktop):
    with desktop() as (root, owner, _):
        seed(root, owner)
        request = page(owner)
        doc = change(request, read(request), "save", text="still editable")
        rid = uuid4().hex
        pending = change(request, doc, "prepare", text=doc["text"], request_id=rid, digest=_hash(doc["text"]))
        restored = change(request, pending, "unsent", expected_revision=doc["revision"], request_id=rid)
        assert restored["text"] == doc["text"] and restored["pending"] == []
        with pytest.raises(HTTPException, match="draft_not_reserved"):
            claim(request, owner, "same", rid, doc["context"], doc["text"])


def test_external_preparation_conflict_restores_original_without_replay(desktop):
    from tcode_agent.server.desktop_drafts import refuse_before_run

    with desktop() as (root, owner, _):
        seed(root, owner)
        request = page(owner)
        rid = uuid4().hex
        text = "请整理实验记录"
        saved = change(request, read(request), "save", text=text)
        pending = change(request, saved, "prepare", request_id=rid, text=text, digest=_hash(text))
        mid = claim(request, owner, "same", rid, saved["context"], text)
        with pytest.raises(HTTPException):
            refuse_before_run(owner, "same", rid, "other")
        refuse_before_run(owner, "same", rid, mid)
        with pytest.raises(HTTPException, match="draft_not_reserved"):
            claim(request, owner, "same", rid, saved["context"], text)
        restored = change(request, pending, "unsent", expected_revision=saved["revision"], request_id=rid)
        assert restored["text"] == text and not restored["pending"]
        print("external admission conflict: wrong ID refused, replay blocked, editor restored")
