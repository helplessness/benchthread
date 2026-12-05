"""Desktop input must survive schema budgeting without admitting denied tools."""
from types import SimpleNamespace

from tcode_agent.context.tool_router import ToolDefinitionRouter
from tcode_agent.runtime.computer import COMPUTER_MODEL_TOOLS
from tcode_agent.tools import ToolRegistry
from tcode_agent.tools.builtin.computer import ComputerTool


def test_real_desktop_catalog_keeps_typing_and_scroll_under_schema_budget(monkeypatch):
    monkeypatch.setattr(ComputerTool, 'runtime_available_to_agent', lambda self, name: True)
    agent = SimpleNamespace(name='build', permission={})
    tools = [SimpleNamespace(name=t.id, description=t.description,
                             parameters=t.parameters.model_json_schema())
             for t in ToolRegistry.all(agent) if hasattr(t.parameters, 'model_json_schema')]
    router = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=8000)
    result = router.route(sorted(tools, key=lambda t: t.name), messages=[],
                          goal='请把网易云音乐搜索框里的内容完整替换为山丘 李宗盛，不提交搜索')
    assert COMPUTER_MODEL_TOOLS <= {t.name for t in result.tools}
    assert result.reason.endswith('schema_budget')
    # A definition not admitted by permissions must never be manufactured.
    denied = router.route([t for t in tools if t.name != 'computer_type_text'], messages=[],
                          goal='操作网易云音乐搜索框')
    assert 'computer_type_text' not in {t.name for t in denied.tools}


def test_active_desktop_loop_survives_terse_followup_and_small_budget():
    tools = [SimpleNamespace(name=name, description='tool', parameters={})
             for name in sorted(COMPUTER_MODEL_TOOLS)]
    router = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=1)
    result = router.route(tools, messages=[], goal='继续', activated_tool_ids=['computer_observe'])
    assert {t.name for t in result.tools} == COMPUTER_MODEL_TOOLS
    assert result.budget_exceeded
    result = router.route(tools, messages=[], goal='不要调用任何工具，只解释', activated_tool_ids=['computer_observe'])
    assert not result.tools


def test_unknown_app_intent_keeps_admitted_input_loop_under_budget():
    tools = [SimpleNamespace(name=name, description='tool', parameters={})
             for name in sorted(COMPUTER_MODEL_TOOLS)]
    result = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=1).route(
        tools, messages=[], goal='继续用 tpet 处理这张照片')
    assert {t.name for t in result.tools} == COMPUTER_MODEL_TOOLS


def test_field_followup_retains_desktop_tools_without_repeating_app_name():
    tools = [SimpleNamespace(name=name, description='tool', parameters={})
             for name in sorted(COMPUTER_MODEL_TOOLS | {'web_search'})]
    messages = [SimpleNamespace(role='user', content='把网易云音乐搜索框替换为山丘 李宗盛'),
                SimpleNamespace(role='assistant', content='已完成'),
                SimpleNamespace(role='user', content='现在把搜索框完整替换为山丘，不提交搜索')]
    router = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=1)
    result = router.route(tools, messages=messages)
    assert COMPUTER_MODEL_TOOLS <= {t.name for t in result.tools}
    assert 'desktop' not in router.categories_for(messages=messages, goal='用内置浏览器搜索框搜索山丘')
    assert 'desktop' not in router.categories_for(messages=messages[:2], goal='不用工具，只解释搜索框是什么')
    unrelated = [SimpleNamespace(role='user', content='在网上搜索论文'), messages[-1]]
    assert 'desktop' not in router.categories_for(messages=unrelated)


def test_upload_continuation_uses_previous_turn_desktop_evidence():
    messages = [SimpleNamespace(role='user', content='用未知应用上传照片'),
                SimpleNamespace(role='assistant', content='文件选择器已打开', tool_calls=[
                    {'tool_name': 'computer_observe'}]),
                SimpleNamespace(role='user', content='继续上传 /Users/example/猫.jpg 并生成结果')]
    router = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=1)
    assert 'desktop' in router.categories_for(messages=messages)
    assert 'desktop' not in router.categories_for(messages=messages, goal='继续用内置浏览器上传照片')
    assert 'desktop' not in router.categories_for(messages=messages, goal='帮我修复上传功能的 Python 代码')
    messages[1].tool_calls = [{'tool_name': 'read'}]
    assert 'desktop' not in router.categories_for(messages=messages)
