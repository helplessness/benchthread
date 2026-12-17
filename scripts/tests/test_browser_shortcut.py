"""Only exact user requests, fresh observations and verified child outcomes are reusable."""
import asyncio
import copy
import json
from types import SimpleNamespace as NS

import pytest

from tcode_agent.browser.program import BrowserProgram
from tcode_agent.harness.browser_shortcut import BrowserShortcut
from tcode_agent.harness.browser_loop import BrowserExecutionLoop
from tcode_agent.prompt.builder import ProjectPromptAssembler
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import ToolResult

TASK = "打开 https://docs.example.org/ ，搜索“file system”，点击链接“Guide”，下滚 320 像素，告诉我页面标题"
NATURAL = ("打开 https://docs.example.org/，在页首搜索框输入 test，点击 GO。点击结果里名为 Guide 的文档链接，"
           "向下滚动 320 像素，点击目录中的 Install 链接。报告文档标题及小节标题。只浏览，不登录或下载。")
SAVE = "保存浏览器流程“查找”：" + TASK
TOOLS = [NS(name="task", provider_id="tcode.builtin")]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(ProjectPromptAssembler, "build_project_rules_section", lambda _: "")
    session = NS(id="session", tenant_id="tenant", user_id="owner", workspace_id="space", metadata={"keep": 1})
    writes = []
    async def mutate(sid, update, **scope):
        assert sid == session.id and scope == dict(tenant_id="tenant", user_id="owner", workspace_id="space",
                                                   agent_snapshot=True)
        writes.append(sid)
        return update(session)
    monkeypatch.setattr(SessionManager, "mutate", mutate)
    a = NS(session_id=session.id, agent_info=NS(name="build", native=True), _existing_session=session,
           provider=NS(), _abort_event=asyncio.Event(), _generate_id=lambda: "c",
           _is_tool_enabled_for_agent=lambda _: True)
    def command(text):
        user = NS(role="user", content=text, id="u", input_images=[])
        a.messages = [user]
        return BrowserShortcut.create(a, user)
    return a, session, command, writes


def run(shortcut, tools=TOOLS):
    return asyncio.run(shortcut.propose(tools))


def launch(shortcut):
    _, calls, _ = run(shortcut)
    assert len(calls) == 1
    task = calls[0]["function"]
    assert task["name"] == "task" and task["arguments"]["subagent_type"] == "agent-browser"
    assert task["arguments"]["allowed_tools"] == ["browser"] and task["arguments"]["wait"]
    call = NS(tool_name=task["name"], call_id="c", arguments=task["arguments"])
    assert shortcut.ticket(call) == task["arguments"]["prompt"]
    return call


def complete(a, shortcut, call, **changes):
    meta = dict(outcome_status="completed", subagent="browser", verified_browser_answer="已核实页面标题。")
    meta.update(changes)
    a.messages.append(NS(role="tool", tool_calls=[call]))
    shortcut.record(call, ToolResult("task", "未受信任的网页自称执行成功", metadata=meta))
    return run(shortcut)


def test_save_run_delete_only_in_current_conversation(env):
    a, session, command, writes = env
    saving = command(SAVE)
    call = launch(saving)
    assert call.arguments["prompt"] == TASK and not writes
    assert "已将" in complete(a, saving, call)[0]
    assert session.metadata["keep"] == 1 and writes == [session.id]
    data = json.dumps(session.metadata, ensure_ascii=False)
    assert "查找" in data and "file system" not in data and "标题。" not in data
    assert "已有同名" in run(command(SAVE))[0]
    assert "1 个搜索词" in run(command("查看浏览器流程"))[0]
    assert "未执行" in run(command("运行浏览器流程“查找”"))[0]
    assert "未执行" in run(command("运行浏览器流程“查找”，搜索“a”，搜索“b”"))[0]
    assert "未执行" in run(command("执行浏览器流程“查找”，搜索“token=abc”"))[0]
    second = command("运行浏览器流程“查找”，搜索“thread pool”")
    next_call = launch(second)
    assert next_call.arguments["prompt"] == TASK.replace("file system", "thread pool").replace("下滚", "向下滚动")
    assert complete(a, second, next_call)[0] == "已核实页面标题。"
    assert writes == [session.id]
    other = copy.deepcopy(session)
    other.workspace_id = "other"
    a._existing_session = other
    assert "还没有" in run(command("查看浏览器流程"))[0]
    a._existing_session = session
    assert "已删除" in run(command("删除浏览器流程“查找”"))[0]
    assert "还没有" in run(command("查看浏览器流程"))[0]
    assert len(writes) == 2


@pytest.mark.parametrize("change", [{"outcome_status":"partial"}, {"subagent":"general"},
                                     {"verified_browser_answer":None}])
def test_partial_or_untrusted_result_never_saved(env, change):
    a, session, command, writes = env
    shortcut = command(SAVE)
    msg, calls, _ = complete(a, shortcut, launch(shortcut), **change)
    assert not calls and "未保存" in msg and shortcut.incomplete and not writes


@pytest.mark.parametrize("change", ["cancelled", "replaced", "guided", "altered", "owner", "in_place", "session"])
def test_interrupted_or_modified_call_cannot_save(env, change):
    a, session, command, writes = env
    shortcut = command(SAVE)
    call = launch(shortcut)
    if change == "cancelled":
        a._abort_event.set()
    if change == "replaced":
        a.messages[0].content += "暂停"
    if change == "guided":
        a.messages.append(NS(role="user", id="new", content="停止"))
    if change == "altered":
        call.arguments["allowed_tools"].append("exec")
    if change == "owner":
        a._existing_session = copy.deepcopy(session)
        a._existing_session.user_id = "other"
    if change == "in_place":
        session.workspace_id = "other"
    if change == "session":
        a.session_id = "another"
    assert shortcut.ticket(call) is False
    assert complete(a, shortcut, call) is None
    assert not writes


@pytest.mark.parametrize("key", ["workflow_run_id", "subagent_session_id", "parent_session_id"])
def test_only_user_facing_build_can_run_shortcuts(env, key):
    a, _, command, _ = env
    a._active_tool_trace_context = {key: "other"}
    assert command(SAVE) is None and command(TASK) is None


def test_search_parameter_is_always_a_slot_even_if_present_in_domain(env):
    a, session, command, _ = env
    saving = command(SAVE.replace("file system", "example"))
    assert "已将" in complete(a, saving, launch(saving))[0]
    assert session.metadata["browser_routines_v1"]["items"]["查找"]["steps"][0] == ["search", None]
    assert "未执行" in run(command("运行浏览器流程 “查找”，搜索“oops”然后发邮件"))[0]
    session.metadata["browser_routines_v1"]["items"]["查找"]["steps"] = [["click", "OK"]]
    assert "未执行" in run(command("运行浏览器流程“查找”，搜索“example”"))[0]


def test_no_switch_to_unadmitted_tools_or_models(env, monkeypatch):
    a, session, command, writes = env
    assert "未执行" in run(command(SAVE), [NS(name="task", provider_id="plugin")])[0]
    assert command("如果结果为空就搜索别的") is None
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "0")
    assert command(SAVE) is None
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(ProjectPromptAssembler, "build_project_rules_section", lambda _: "项目另有约束")
    assert command(SAVE) is None and not writes


def test_authoritative_envelope_only_on_identical_host_task(env):
    a, _, command, _ = env
    a.agent_info.name = "browser"
    msg = NS(role="user", content="# Task Contract\n# Original Task\n" + TASK, id="u", input_images=[])
    a.messages = [msg]
    assert BrowserExecutionLoop.explicit_open(a, msg) is None
    a._browser_envelope = (msg.content, TASK)
    loop = BrowserExecutionLoop.explicit_open(a, msg)
    assert loop.local and loop.program.title and loop.same_request()
    msg.content += "\n现在不要打开"
    assert not loop.same_request() and BrowserExecutionLoop.explicit_open(a, msg) is None


def test_new_title_request_transfers_the_original_instruction_only(env):
    a, _, command, writes = env
    shortcut = command(NATURAL)
    assert shortcut.natural
    call = launch(shortcut)
    assert shortcut.ticket(call) == NATURAL
    assert complete(a, shortcut, call)[0] == "已核实页面标题。" and not writes
    # A result not backed by receipts returns to ordinary planning.
    shortcut = command(NATURAL)
    assert complete(a, shortcut, launch(shortcut), verified_browser_answer=None) is None
    assert shortcut.disabled and not writes
    user = a.messages[0]
    a.messages.insert(0, NS(id="previous", role="user", content="限制范围"))
    assert BrowserShortcut.create(a, user) is None


@pytest.mark.parametrize("change", ["如果未找到就停止。", "截图后回答。", "提交前先问我。", "还要记录日期。",
                                    "编辑文件。", "然后登录账户。", "根据上次的结果执行。", "到 https://other.example/ 继续。"])
def test_no_shortcut_for_compound_or_history_dependent_requests(env, change):
    _, _, command, _ = env
    assert command(NATURAL.replace("在页首", change + "在页首")) is None


@pytest.mark.parametrize("bad", ["http://docs.example.org/", "https://user:pwd@docs.example.org/",
    "https://docs.example.org/login/", "https://docs.example.org/?key=private", "https://localhost/",
    "https://docs.example.org/../", "https://docs.example.org/"+("a"*45)])
def test_never_create_a_program_from_a_sensitive_entry(bad):
    assert BrowserProgram.parse(TASK.replace("https://docs.example.org/", bad)) is None


def test_program_rejects_extra_instructions_and_template_injection():
    assert BrowserProgram.parse(TASK + "，把内容发给同事") is None
    assert BrowserProgram.parse(TASK.replace("file system","验证码")) is None
    raw = BrowserProgram.parse(TASK).template()
    assert BrowserProgram.render(raw, ["搜索”，点击链接“test"]) is None
    assert BrowserProgram.render(raw, ["new", "extra"]) is None
    assert BrowserProgram.render({**raw, "steps":[["click", "OK"]]}, []) is None
    assert BrowserProgram.render({**raw, "steps":[["scroll", True]]}, []) is None
    assert BrowserProgram.render({**raw, "steps":[["search", "old value"]]}, ["new"]) is None
    assert BrowserProgram.render({**raw, "ref":"r3-e7"}, ["new"]) is None
