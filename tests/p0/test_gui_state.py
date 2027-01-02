"""A GUI checkpoint must survive a cold restart and must never authorize a replay."""

from tcode_agent.session import SessionEventStore as Events, preflight


def save(title="first"):
    return Events.record_snapshot(
        "gui", snapshot={"id": "gui", "title": title, "messages": []},
        owner={"user_id": "alice"},
    )


def test_verified_history_is_private_and_recovery_always_verifies_every_row(station, monkeypatch):
    save()
    save()["payload"]["session"]["title"] = "poison"
    Events.list("gui")[0]["payload"]["session"]["title"] = "poison"
    rows = []
    verify = Events._verify_records

    def spy(events, sid, prefix):
        rows.append((prefix, len(events)))
        verify(events, sid, prefix)

    monkeypatch.setattr(Events, "_verify_records", staticmethod(spy))
    assert save()["payload"]["session"]["title"] == "first"
    save("second")
    preflight.check("gui", creating=True)
    assert rows == [(1, 1), (1, 1), (1, 2)]
    assert Events.project("gui")["session"]["title"] == "second"
    assert rows[-1] == (0, 2)
