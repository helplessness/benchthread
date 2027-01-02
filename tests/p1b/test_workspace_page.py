"""Desktop uses ordinary Web endpoints, with a scoped page identity."""
import secrets

import pytest

from tcode_agent.server import auth
from test_devices import Device


def signed_in(lab, owner):
    d = Device(lab, owner)
    return d.adopt(d.login(workspace_session="web"))


def rotate_with_receipt(d):
    key = secrets.token_urlsafe(32)
    d.adopt(d.refresh(workspace_session="web", receipt_key=key))
    proof = dict(d.renew, receipt_key=key)
    proof.pop("refresh_token")
    return proof


@pytest.mark.parametrize("reason", ["revoke", "expire", "tamper", "relogin"])
def test_pending_refresh_receipt_denied_after_transition(lab, reason):
    owner = lab.owner()
    d = signed_in(lab, owner)
    proof = rotate_with_receipt(d)
    if reason == "revoke":
        owner.call("devices/" + d.device, "DELETE")
    elif reason == "relogin":
        signed = Device(lab, owner, installation=d.installation)
        signed.adopt(signed.login(workspace_session="web")).me()
    else:
        with auth._connect() as db:
            if reason == "expire":
                db.execute("UPDATE site_ephemeral SET expires=0 WHERE purpose='rotation'")
            else:
                db.execute("UPDATE site_ephemeral SET session='broken' WHERE purpose='rotation'")
    assert d.post("refresh-receipt", proof).status_code == 401
    d.me(401 if reason in ("revoke", "relogin") else 200)


def test_refresh_receipt_cannot_upgrade_an_ordinary_grant(lab):
    d = Device(lab, lab.owner()).connect()
    proof = rotate_with_receipt(d)
    assert d.post("refresh-receipt", proof).status_code == 401
    with auth._connect() as db:
        assert not db.execute("SELECT 1 FROM site_ephemeral WHERE purpose='rotation'").fetchone()
