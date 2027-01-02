"""Changing a macOS mount number is distinct from replacing the data or lock."""
import sys

import pytest

from tcode_agent.maintenance.guard import Control, Blocked
from tcode_agent.maintenance.paths import digest, identity, read_json, write_json

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Darwin volume numbering")


def previous_boot(c, *, legacy=False, tamper=""):
    record = read_json(c.approval)
    for field in ("object", "lock"):
        record[field][0] += 17
    if legacy:
        record["targets"].pop("desktop_birth", None)
    if tamper == "birth":
        record["targets"]["desktop_birth"] = "wrong"
    elif tamper:
        record[tamper][1] += 1
    del record["checksum"]
    record["checksum"] = digest(record)
    write_json(c.approval, record, shared=True)
    return c.approval.read_bytes()


@pytest.mark.parametrize("legacy", (False, True))
def test_clean_same_pair_only_rebinds_on_desktop_launch(home, desktop, legacy):
    with desktop() as (root, scope, c):
        pass
    before = previous_boot(c, legacy=legacy)
    assert Control(root).preflight()["registered"]
    assert c.approval.read_bytes() == before
    with pytest.raises(Blocked, match="root_replaced"), Control(root).hold():
        pass
    with desktop() as (_, _, other):
        assert other.claim["object"] == identity(root)
        assert other.claim["lock"] == identity(c.lock)
        assert other.claim["targets"]["desktop_birth"] == other._desktop_stamp()
    with desktop() as (_, _, other):
        assert other.scope["desktop"] == "committed"
