"""E73 U1, K10 and sole-administrator recovery on sealed, disposable roots."""
import json
import secrets

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.relocate import move
from tcode_agent.maintenance.site_recovery import audit
from tcode_agent.maintenance.snapshot import _files, capture, immutable, verified
from tcode_agent.research.experience_store import ResearchExperienceStore
from tcode_agent.research.knowledge_search import KnowledgeSearch
from tcode_agent.server import auth
from tcode_agent.skill.site_catalog import package_digest
from test_assets import seed, context, inspect
from test_devices import Device
from test_site_workflows import prepare, signed


def test_s0_cannot_restore_consumed_invite_password_device_or_member(sites, monkeypatch):
    existing, revoked, joined = [v+"@example.test" for v in ("stays", "leaves", "new")]
    with sites(TCODE_SITE_WIKI="1") as lab:
        root, new = lab.root, lab.home/"next"
        a = lab.owner()
        who, instance = a.uid, a.user["instance_id"]
        target = a.create(existing)["user_id"]
        removed = a.create(revoked)["user_id"]
        b = lab.web(existing)
        d = Device(lab, a).connect()
        code = Device(lab, a).approve()
        entry = a.invite(joined)
        one, two = prepare(lab, a), prepare(lab, b, "two")
        with signed(a):
            record_a = seed(root, one, "violet")
        with signed(b):
            record_b = seed(root, two, "blue")
        grant = a.call("paper-wiki/shares", workspace_id="demo", target_type="page",
                       target_id="page-one", grantee_user_ids=[target])["shares"][0]
        assert b.get("paper-wiki/shared-sources")["sources"]
        base = root / ".tcode/site-skills"
        folder = base/"operator"/"log"/"1"
        folder.mkdir(parents=True)
        (folder/"SKILL.md").write_text("---\nname: log\ndescription: labnotes\n---\noriginal")
        package = dict(id="log", source="operator", version="1", sha256=package_digest(folder),
                       agents=["build"], tenants=[a.tid], capabilities=["instructions"])
        (base/"catalog.json").write_text(json.dumps({"version": 1, "packages": [package]}))
        key = "skills?workspace_id=demo"
        sid = b.get(key)["skills"][0]["skill_id"]
        activate = "skills/"+sid+"/activation"
        for user in a, b:
            user.call(activate, "PATCH", enabled=True, agent="build", workspace_id="demo")

    monkeypatch.setenv("TCODE_SITE_ORIGIN", lab.origin)
    with Control(root).hold() as source:
        s0 = capture(source, freeze=False)
        old, _ = verified(source, s0)
        assert audit(old/"data", source)[1]["users"] == 3
        original = _files(old)
    with sites(TCODE_SITE_WIKI="1") as lab:
        a = lab.owner()
        a.call("devices/"+d.device, "DELETE")
        a.call("tenants/lab/members/"+target, "PATCH", role="admin")
        a.call("tenants/lab/members/"+removed, "DELETE")
        payload = dict(email=joined, password=lab.password, invitation=entry["invitation"],
                       request_id=secrets.token_urlsafe())
        c = lab.web()
        c.call("invitations/accept", **payload)
        later = c.uid
        a.call("paper-wiki/shares/"+grant["share_id"]+"?workspace_id=demo", "DELETE")
        a.call(activate, "PATCH", enabled=False, agent="build", workspace_id="demo")
        with signed(a):
            xp, _ = ResearchExperienceStore.append(**context(one), kind="decision", title="same", summary="updated",
                occurred_at="2026-01-02T00:00:00Z", experience_key="same", expected_revision=1)
            (one/"note.txt").write_text("new file, same name")
        changed = lab.password + "-second"
        a.call("auth/password", current_password=lab.password, new_password=changed)

    before = _files(root)
    with Control(root).hold() as source:
        with pytest.raises(Blocked, match="site_identity_mismatch"):
            audit(old/"data", source)
        result = move(source, new, "approved-U1", web=True)
        assert result["snapshot"] != s0
    assert before == _files(root) and original == _files(old)
    with Control(new).hold(inspect_only=True) as received:
        before = _files(new)
        approved = audit(new, received)
        assert audit(new, received) == approved and before == _files(new)
        assert approved[1]["users"] == 4 and approved[1]["site_removed"] == 1
        with immutable(new/".tcode/auth.sqlite") as db:
            assert db.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM site_codes").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM site_invites WHERE status='consumed'").fetchone()[0] == 1
    with pytest.raises(Blocked):
        with sites():
            pytest.fail("retired site reopened")

    with sites(root=new, TCODE_SITE_WIKI="1") as moved:
        moved.web().login("owner@example.test", status=401)
        a = moved.owner(password=changed)
        d.client = code.client = moved.client()
        d.me(401)
        assert d.refresh().status_code == 401 and code.exchange().status_code == 401
        moved.web().call("invitations/accept", status=403, **payload)
        assert a.uid == who and a.user["instance_id"] == instance
        b = moved.web(existing)
        assert b.uid == target and b.user["role"] == "admin"
        assert moved.web(joined).uid == later
        left = moved.web(revoked)
        assert left.uid == removed and not left.tid
        left.get("sessions", 403)
        assert not b.get("paper-wiki/shared-sources")["sources"]
        assert not a.get(key)["skills"][0]["agent_states"]["build"]["enabled"]
        assert b.get(key)["skills"][0]["agent_states"]["build"]["enabled"]
        with signed(b):
            inspect(new, new/two.relative_to(root), "blue", record_b)
        with signed(a):
            relocated = new/one.relative_to(root)
            item = ResearchExperienceStore.get(xp.experience_id, **context(relocated))
            assert item.summary == "updated"
            assert KnowledgeSearch(**context(relocated)).read(record_a[1][0])["content"] == "violet page"
            from tcode_agent.evidence.store import EvidenceStore
            # A different file with the same name cannot silently validate a
            # citation. Retain the old record but refuse to send it as fact.
            with pytest.raises(LookupError, match="原件不可用"):
                KnowledgeSearch(**context(relocated)).read(record_a[1][1])
            record = EvidenceStore.get("evidence-one", workdir=str(relocated))
            assert record.content == "violet excerpt" and record.locator == "p.1"


def test_sole_administrator_recovery_does_not_reopen_bootstrap(sites, monkeypatch):
    with sites(TCODE_SITE_PROFILE="chat") as lab:
        actor = lab.owner()
        user = actor.uid
        d = Device(lab, actor).connect()
        actor.create("other@example.test")
        regular = lab.web("other@example.test")
        actor.invite("future@example.test")
    new = lab.home / "recovered"
    monkeypatch.setenv("TCODE_SITE_ORIGIN", lab.origin)
    with Control(lab.root).hold() as control:
        with pytest.raises(Blocked, match="site_administrator_required"):
            move(control, lab.home/"bad", "offline-T3", web=True, reset_admin=(regular.uid, "updated-pw-not-used"))
        move(control, new, "offline-T3", web=True, reset_admin=(user, "fresh-operator-password"))
    with Control(new).hold(inspect_only=True) as received:
        assert audit(new, received)[1]["users"] == 2
        assert received.scope["profile"] == "chat"
    with sites(root=new) as moved:
        moved.web().login("owner@example.test", status=401)
        repaired = moved.owner(password="fresh-operator-password")
        assert repaired.uid == user and repaired.user["site_admin"]
        assert not repaired.get("tenants/lab/invitations")["invitations"]
        assert moved.web("other@example.test").uid == regular.uid
        d.client = moved.client()
        d.me(401)
        with auth._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM site_decisions WHERE kind='offline_admin_recovery'").fetchone()[0] == 1
