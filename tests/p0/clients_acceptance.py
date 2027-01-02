"""Opt-in model client contracts, without any installed CLI, login or external service.

Run python -m pytest tests/p0/clients_acceptance.py from the repository root.
The slow path exercises each adapter over real stdio and an offline child process.
The CLI, models, approval outcome and usage reports are all synthetic.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
import test_subscription_consent as consent
from fastapi import HTTPException

from tcode_agent.providers import (
    ChatMessage,
    ToolDefinition,
    client_process,
    clone_provider,
    create_provider,
)
from tcode_agent.providers import client_routes as routes
from tcode_agent.providers import subscriptions as sub
from tcode_agent.server.desktop_models import model_settings

host = consent.host
action = consent.action
Blocked = sub.SubscriptionBlocked
script = Path(__file__).with_name("clients_peer.py").read_text(encoding="utf-8")
tools = [
    ToolDefinition(
        "host_read",
        "test tool",
        {
            "type": "object",
            "required": ["key"],
            "properties": {"key": {"type": "string"}},
            "additionalProperties": False,
        },
    )
]
uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


@pytest.fixture
def machine(host, monkeypatch):
    folder = host / "bin"
    folder.mkdir()

    # Only replace the final executable loader. Resolve the real host-owned recipe
    # first. Refuse to launch any executable outside this test's private bin.
    def isolated_program(path):
        assert path.resolve().parent == folder.resolve()
        assert path.read_text(encoding="utf-8") == script
        return sys.executable, "-I", "-B", "-X", "utf8", str(path)

    monkeypatch.setattr(client_process, "_program", isolated_program)
    monkeypatch.setenv("TCODE_CLIENT_BIN_DIR", str(folder))
    monkeypatch.setenv("TCODE_CLIENT_LOGIN_HOME", str(host))
    for var in [
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CURSOR_API_KEY",
        "GITHUB_TOKEN",
        "HTTPS_PROXY",
        "ANTHROPIC_BASE_URL",
        "PYTHONPATH",
    ]:
        monkeypatch.setenv(var, "synthetic-rejected-value")
    google = host / ".gemini"
    google.mkdir()
    (google / "settings.json").write_text('{"security":{"auth":{"selectedType":"oauth-personal"}}}')
    (google / "google_accounts.json").write_text('{"active":"person@laboratory.invalid"}')
    (folder / "events").touch()
    return folder


def place(file):
    if os.name == "nt":
        file = file.with_name(file.name + ".exe")
    file.write_text(script, encoding="utf-8")
    file.chmod(0o700)
    return file


def events(folder):
    return [json.loads(v) for v in (folder / "events").read_text().splitlines() if v]


def count(folder):
    return len([e for e in events(folder) if e["event"] == "model"])


def mode(folder, m):
    (folder / "mode").write_text(m)


async def listing():
    result = await model_settings({"action": "list"})
    return {c["id"]: c for c in result["subscriptions"]["clients"]}


async def authorize(kind, launch_id, selected):
    info = (await action("inspect", kind, allow_read=True, allow_launch=True, launch_id=launch_id))[
        "review"
    ]
    assert selected in info["models"]["chat"]
    assert not set(info["models"]["chat"]) & {"fast", "auto", "paid", "payg"}
    assert not info["meters"] and not (info["models"]["decision"] or info["models"]["embedding"])
    assert "person@laboratory" not in json.dumps(info)
    response = await action(
        "authorize", kind, ticket=info["ticket"], allow_inference=True, model=selected, included_only=True
    )
    return response


async def roundtrip(folder, kind, cmd, first, second):
    n = count(folder)
    info = (await listing())[kind]
    command = routes.adapter_name(kind) if info.get("adapter_selected") else cmd
    assert info["mode"] == "client" and info["command"] == command and info["launch_id"]
    grant = await authorize(kind, info["launch_id"], first)
    assert sub.selected() == kind
    if info.get("adapter_selected"):
        with pytest.raises(HTTPException):
            await action("forget_adapter", kind, confirm=True)
    old = create_provider(str(folder.parent.parent / "site"))
    snapshot = sub.read_state()
    live = await action("live", kind)
    assert sub.read_state() == snapshot and live["active_grant"]["model"] == first
    with pytest.raises(HTTPException):
        await action("switch", kind, confirm=True, model="auto")
    with pytest.raises(HTTPException):
        await action("switch", kind, model=second)
    with pytest.raises(HTTPException):
        await action("switch", kind, confirm=True, model=second, endpoint="fake")
    assert sub.read_state() == snapshot
    result = await action("switch", kind, confirm=True, model=second)
    assert result["default_chat"] == "client-" + kind + "/" + second
    changed = result["subscriptions"]["grants"][kind]
    assert changed["expires"] == grant["subscriptions"]["grants"][kind]["expires"]
    assert not changed["meters"]
    with pytest.raises(Blocked):
        await old.chat([ChatMessage("user", "stale step")])
    assert count(folder) == n
    agent = create_provider(str(folder.parent.parent / "site"))
    worker = clone_provider(agent)
    assert agent is not worker and agent.model_ref == worker.model_ref == result["default_chat"]
    messages = [
        ChatMessage("system", "test"),
        ChatMessage(
            "user",
            "host tool",
            images=[{"data_url": uri, "source": "computer_observation"}],
            requires_computer_image=True,
        ),
    ]
    reply = await worker.chat(messages, tools)
    assert reply.usage["total_tokens"] == 9 and reply.tool_calls[0]["function"]["name"] == "host_read"
    assert not reply.content and reply.action_commentary == "I’ll check the original. That will settle the discrepancy."
    messages.extend(
        [
            ChatMessage("assistant", "", tool_calls=reply.tool_calls),
            ChatMessage("tool", "synthetic approval", tool_call_id=reply.tool_calls[0]["id"]),
        ]
    )
    answer = await worker.chat(messages, tools)
    assert answer.content == "host approved"
    assert count(folder) == n + 2
    steps = [e for e in events(folder) if e["event"] == "model"][-2:]
    assert all(e["model"] == second and e["cmd"] == cmd and e["images"] == 1 for e in steps)
    await action("revoke", kind, confirm=True)
    assert sub.selected() == sub.PAUSED
    with pytest.raises(Blocked):
        await worker.chat(messages, tools)
    assert count(folder) == n + 2


@pytest.mark.parametrize("kind", sub.CLIENTS)
def test_each_route_proposes_a_host_tool_and_accepts_only_its_result(machine, kind):
    async def scenario():
        installed = routes.ROUTES.get(kind)
        cmd = installed[0].command if installed else routes.adapter_name(kind)
        place(machine / cmd)
        await listing()
        assert not events(machine)
        models = ("sonnet", "opus") if kind == "claude" else ("alpha", "beta")
        await roundtrip(machine, kind, cmd, *models)
        assert not any(event["event"] == "authenticate" for event in events(machine))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "kind,m", [("cursor", "extension"), ("cursor", "legacy"), ("kiro", "v2"), ("kiro", "config"), ("kiro", "noidentity")]
)
def test_wire_variants(kind, m, machine):
    async def scenario():
        cmd = routes.ROUTES[kind][0].command
        place(machine / cmd)
        mode(machine, m)
        await roundtrip(machine, kind, cmd, "alpha", "beta")

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["claude", "cursor", "gemini", "kiro"])
def test_rejection_boundaries(kind, machine):
    async def scenario():
        program = place(machine / routes.ROUTES[kind][0].command)
        item = (await listing())[kind]
        selected = "sonnet" if kind == "claude" else "alpha"
        launch_id = item["launch_id"]
        with pytest.raises(HTTPException):
            await action("inspect", kind, allow_read=True)
        with pytest.raises(HTTPException):
            await action(
                "inspect",
                kind,
                allow_read=True,
                launch_id=launch_id,
                allow_launch=True,
                command=str(machine / "untrusted-program"),
            )
        with pytest.raises(HTTPException):
            await action("inspect", kind, allow_read=True, launch_id="9" * 64, allow_launch=True)
        assert not events(machine)

        async def inspect():
            return await action("inspect", kind, allow_read=True, launch_id=launch_id, allow_launch=True)

        for blocked in (
            ["empty", "api", "overage"]
            + ([] if kind == "claude" else ["quota", "autoapprove", "balance"])
        ):
            mode(machine, blocked)
            with pytest.raises(HTTPException):
                await inspect()
        if kind == "cursor":
            mode(machine, "cursor_fast")
            assert (await inspect())["review"]["models"]["chat"] == ["beta"]
        if kind == "gemini":
            google = machine.parent / ".gemini"
            mode(machine, "ok")
            for k in ("gemini-api-key", "gateway", "vertex-ai"):
                (google / "settings.json").write_text(
                    json.dumps({"security": {"auth": {"selectedType": k}}})
                )
                with pytest.raises(HTTPException):
                    await inspect()
            (google / "settings.json").write_text('{"security":{"auth":{"selectedType":"oauth-personal"}}}')
            (google / "google_accounts.json").write_text('{"active":"person@gmail.com"}')
            with pytest.raises(HTTPException):
                await inspect()
            (google / "google_accounts.json").write_text('{"active":"person@laboratory.invalid"}')
        mode(machine, "ok")
        key = (await inspect())["review"]["ticket"]
        with pytest.raises(HTTPException):
            await action("authorize", kind, allow_inference=True, ticket=key, model=selected)
        assert not sub.active()
        await authorize(kind, launch_id, selected)
        worker = clone_provider(create_provider(str(machine.parent.parent / "site")))
        messages = [ChatMessage("user", "synthetic request")]
        for bad in ("changed", "api"):
            mode(machine, bad)
            with pytest.raises(Blocked):
                await worker.chat(messages, tools)
        assert count(machine) == 0
        mode(machine, "ok")
        with pytest.raises(Blocked):
            await worker.chat(messages, tools, base_url="not-allowed")
        with pytest.raises(Blocked):
            await worker.chat(messages, tools, model="api")
        with pytest.raises(Blocked):
            await worker.chat([ChatMessage("user", "missing image", requires_computer_image=True)], tools)
        assert count(machine) == 0
        for bad in ["invalid", "duplicate", "unknown", "badargs", "double", "permission", "reroute"] + (
            [] if kind == "claude" else ["wrong", "selftool", "cost"]
        ):
            mode(machine, bad)
            n = count(machine)
            with pytest.raises(Blocked):
                await worker.chat(messages, tools)
            assert count(machine) == n + 1
        mode(machine, "ok")
        n = count(machine)
        program.write_text(script + "\n# installation changed", encoding="utf-8")
        with pytest.raises(Blocked):
            await worker.chat(messages, tools)
        assert count(machine) == n

    asyncio.run(scenario())


def test_cancel_no_replay(machine):
    async def scenario():
        kind = "cursor"
        place(machine / "cursor-agent")
        item = (await listing())[kind]
        await authorize(kind, item["launch_id"], "alpha")
        agent = create_provider(str(machine.parent.parent / "site"))
        mode(machine, "hang")
        t = asyncio.create_task(agent.chat([ChatMessage("user", "hanging")], tools))
        async with asyncio.timeout(15):
            while not count(machine):
                await asyncio.sleep(0.02)
        assert sub.busy()
        with pytest.raises(HTTPException):
            await action("switch", kind, model="beta", confirm=True)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert not sub.busy() and count(machine) == 1
        mode(machine, "ok")
        await action("switch", kind, model="beta", confirm=True)
        assert count(machine) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("m", ["claude_limit", "claude_overage", "claude_exhausted", "cost", "stream_cost"])
def test_meter_and_blocking(m, machine):
    async def scenario():
        kind = "claude" if m.startswith("claude") else "kiro"
        first, other = ("sonnet", "opus") if kind == "claude" else ("alpha", "beta")
        place(machine / routes.ROUTES[kind][0].command)
        launch = (await listing())[kind]["launch_id"]
        await authorize(kind, launch, first)
        provider = create_provider(str(machine.parent.parent / "site"))
        messages = [ChatMessage("user", "usage marker")]
        mode(machine, m)
        if m == "claude_limit":
            response = await provider.chat(messages, tools)
            assert response.reported_model == "claude-sonnet-4-6"
            assert (await action("live", kind))["active_grant"]["meters"]["five_hour"]["percent"] == 34
            next_model = await action("switch", kind, model=other, confirm=True)
            assert next_model["subscriptions"]["grants"][kind]["meters"]["five_hour"]["percent"] == 34
        else:
            with pytest.raises(Blocked):
                await provider.chat(messages, tools)
            assert (await model_settings({"action": "list"}))["subscriptions"]["grants"][kind]["blocked"]
            assert count(machine) == 1
            mode(machine, "ok")
            with pytest.raises(Blocked):
                await provider.chat(messages, tools)
            with pytest.raises(HTTPException):
                await action("switch", kind, model=other, confirm=True)
            assert count(machine) == 1
            await authorize(kind, launch, first)
            replacement = create_provider(str(machine.parent.parent / "site"))
            assert (await replacement.chat(messages, tools)).tool_calls
            assert count(machine) == 2

    asyncio.run(scenario())


def test_cursor_conflicting_selection_blocks_before_sending(machine):
    async def scenario():
        kind = "cursor"
        place(machine / routes.ROUTES[kind][0].command)
        launch = (await listing())[kind]["launch_id"]
        await authorize(kind, launch, "beta")
        worker = create_provider(str(machine.parent.parent / "site"))
        for conflict in ("select_redirect", "select_fast"):
            mode(machine, conflict)
            with pytest.raises(Blocked):
                await worker.chat([ChatMessage("user", "synthetic")], tools)
        assert not count(machine)
        assert (await listing())[kind]["mode"] == "client"
        assert (await model_settings({"action": "list"}))["subscriptions"]["grants"][kind]["blocked"]

    asyncio.run(scenario())


def test_picker_pins_only_one_host_file_and_never_grants_or_falls_back(machine):
    async def scenario():
        kind, cmd = "aider", "trusted acp bridge"
        program = place(machine / cmd)
        item = (await listing())[kind]
        assert item["adapter_pick"] and not item.get("launch_id")
        for source, invalid in (("claude", str(program)), ("opencode-go", str(program)),
                                (kind, "relative"), (kind, str(machine)), (kind, str(machine / "missing"))):
            with pytest.raises(HTTPException):
                await action("register_adapter", source, file=invalid)
        with pytest.raises(HTTPException):
            await action("register_adapter", kind, file=str(program), args="--other")
        await action("register_adapter", kind, file=str(program))
        assert not events(machine) and not sub.active() and not sub.read_state()["grants"]
        assert (await listing())[kind]["executable"] == str(program)
        await roundtrip(machine, kind, cmd, "alpha", "beta")
        # A modified binary and an alternate command cannot revive the grant.
        place(machine / routes.adapter_name(kind))
        n = len(events(machine))
        program.write_text(script + "\n# new version", encoding="utf-8")
        stale = (await listing())[kind]
        assert stale["adapter_selected"] and not stale.get("launch_id")
        program.unlink()
        assert not (await listing())[kind].get("launch_id")
        assert len(events(machine)) == n
        await action("forget_adapter", kind, confirm=True)
        assert not (await listing())[kind]["adapter_selected"]
        assert not sub.read_state()["grants"] and sub.selected() == sub.PAUSED
        assert len(events(machine)) == n

    asyncio.run(scenario())
