"""Fresh-page proof, scoped reuse and lossless indexing of browser receipts."""
import copy
import json
import sqlite3

import pytest

from tcode_agent.browser.desktop import _bound_observation
from tcode_agent.browser.program import BrowserProgram
from tcode_agent.browser.sequence import links, literal_plan, parse_plan, verified
from tcode_agent.browser.title_report import accepts_title_report, literal_title_plan, render_titles
from tcode_agent.browser.trail import BrowserTrail
from tcode_agent.session import store_sqlite
from tcode_agent.tools.builtin.browser import BrowserParameters, DesktopBrowserParameters


URL = "https://docs.example.org/"


def page(index, path="", rev=1):
    return dict(url=URL + path, title=path or "Home", h1=path or "Home", history_index=index, http_status=200,
                page_revision=rev, restricted=False, viewport={"y": 0}, elements=[])


def link(name, href, ref="r1-e0"):
    return dict(tag="a", text=name, href=URL + href, ref=ref)


def proposal(*items):
    return "\n".join(json.dumps(item, ensure_ascii=False) for item in items)


def test_single_entry_history_must_follow_user_sequence():
    text = "点击链接“Guide”，向下滚动 500 像素。再后退一次，前进一次。"
    intended = [{"link":"Guide"},{"scroll":500},{"history":"back"},{"history":"forward"}]
    assert literal_plan(text) == intended
    assert parse_plan(proposal(*intended), text) == intended
    assert literal_plan('Click link "Guide", go back, go forward') == [intended[0], *intended[2:]]
    assert not parse_plan(proposal(*intended[1:]), text)
    assert not parse_plan(proposal(*intended[:2], intended[-1]), text)
    assert not parse_plan(proposal(intended[0], intended[2]), text)
    assert not parse_plan(proposal(*intended), text.replace("再后退", "不要后退"))
    assert not parse_plan(proposal(*intended), text.replace("后退一次", "后退两次"))
    assert not parse_plan(proposal(*intended), text.replace("再后退", "如果完成就后退"))
    assert not literal_plan('点击链接“First”，后退一次，点击链接“Other”，前进一次。')
    assert not literal_plan('点击链接“Guide”，后退一次，后退一次')
    assert not literal_plan('点击链接“Guide”，' + '后退一次，前进一次，' * 3)
    assert not literal_plan('点击链接“Guide”，' + '下滚 100 像素，' * 10 + '后退一次')
    assert not parse_plan('{"history":"back","url":"https://docs.example.org/"}', text)


def test_trail_retains_neither_refs_nor_fields_and_drops_forward_branch(monkeypatch):
    monkeypatch.delenv("TCODE_BROWSER_HISTORY", raising=False)
    start = page(5)
    start["elements"] = [link("Second", "b"), link("Misc", "c"),
                         {"kind":"search","text":"Search","value":"private text"}]
    first, second = page(6, "a", 2), page(6, "b", 4)
    trail = BrowserTrail()
    trail.remember("open",start)
    assert not trail.target("back",start)
    trail.remember_targets(start,[{"link":"Second"}])
    assert trail.expected_href("Second") == URL + "b"
    assert set(trail.visits[5]) == {"index","url","title","h1","links"}
    assert trail.visits[5]["links"] == {"Second":URL+"b"}
    assert not BrowserTrail().expected_href("Second")
    trail.remember("click",first)
    assert trail.target("back",first)["url"] == URL
    assert not trail.target("back",dict(first,history_index=10))
    assert not trail.target("back",dict(first,url=URL+"changed"))
    trail.remember("back",dict(start,history_matched=True))
    assert trail.target("forward",start)["url"] == URL + "a"
    trail.remember("click",second)
    trail.remember("back",dict(start,history_matched=True))
    assert trail.target("forward",start)["url"] == URL + "b"
    trail.remember("click",dict(second, url="https://else.example/path"))
    assert not trail.target("back",dict(second, url="https://else.example/path"))
    trail.remember("click",page(15,"gap"))
    assert set(trail.visits) == {15}
    monkeypatch.setenv("TCODE_BROWSER_HISTORY","0")
    trail.remember("observe",start)
    assert not trail.visits and trail.current is None


@pytest.mark.parametrize("changed", [{"history_matched":False}, {"history_index":3}, {"page_revision":2},
                                    {"http_status":403}, {"url_changed":False}, {"title":"Different"},
                                    {"h1":"Other"}, {"url":URL+"another"}, {"restricted":True}])
def test_history_match_requires_a_new_confirmed_page(changed):
    before = page(1, "article", 2)
    after = dict(page(0,rev=3), history_matched=True, url_changed=True)
    step = {"history":"back","visit":{"index":0,"url":URL,"title":"Home","h1":"Home"}}
    assert verified(step,before,after)
    assert not verified(step,before,dict(after,**changed))
    assert not verified(step,dict(before,history_index=4),after)
    assert not verified(step,dict(before,url="https://other.example/path"),after)


def test_exact_named_observations_survive_both_limits_without_selecting_a_tie():
    view = page(0)
    view["text"] = "a" * 6000
    view["elements"] = [dict(link("Other "+str(i), "other"), in_view=True) for i in range(170)]
    view["elements"] += [link("Target", "a"), link("More", "b"), link("Target","other")]
    _bound_observation(view,{"expected_link":"Target","upcoming_links":["More"]})
    assert len(json.dumps(view,ensure_ascii=False)) <= 10000 and view["elements_truncated"]
    assert len(links(view,{"link":"Target"})) == 2
    assert links(view,{"link":"More"})[0]["href"] == URL+"b"
    assert not links(dict(view,ambiguous_links=["more"]),{"link":"More"})
    assert not links(dict(view,target_pending=True),{"link":"More"})
    same = [link("Quick Start","guide"),dict(link("quick  START","guide","r2-e1"),in_view=True)]
    assert links(dict(view,elements=same),{"link":"Quick start"}) == [same[1]]
    same[0]["href"] = URL+"other"
    assert len(links(dict(view,elements=same),{"link":"Quick start"})) == 2


def test_title_route_requires_all_moves_and_no_unknown_clauses():
    text = f'打开 {URL}，点击“Guide”链接。后退一次回到 Home 文档，再点击“More”链接。告诉我依次点击打开的两个页面标题。'
    plan = literal_title_plan(text)
    assert plan == [{"link":"Guide"},{"history":"back","return_heading":"Home"},{"link":"More"}]
    assert not accepts_title_report(text,[plan[0],plan[2]])
    assert not literal_title_plan(text.replace("后退一次","回到刚才"))
    assert not literal_title_plan(text.replace("Guide","Download"))
    assert not literal_title_plan(text.replace("再点击","仅在看到图画时再点击"))
    assert not literal_title_plan(text.replace("两个","三个"))
    assert not literal_title_plan(text+"另请翻译。")
    rows = [dict(page(0),action="open"),dict(page(1,"guide"),action="click",kind="a",control="Guide",url_changed=True),
            dict(page(0),action="back",url_changed=True,history_matched=True),
            dict(page(1,"more"),action="click",kind="a",control="More",url_changed=True)]
    assert "Guide" in render_titles(text,plan,rows)
    assert not render_titles(text,plan,[*rows[:2],dict(rows[2],url=URL+"stale"),rows[3]])
    current = f'打开 {URL}，点击“Guide”链接。后退一次。告诉我当前页面标题。'
    assert render_titles(current,literal_title_plan(current),rows[:3]) == "当前页面标题为「Home」。"
    rows[2]["history_matched"] = False
    assert not render_titles(text,plan,rows)


def test_saved_browser_program_keeps_directions_only():
    task = f'打开 {URL}，点击链接“Guide”，后退一次，前进一次，告诉我页面标题'
    program = BrowserProgram.parse(task)
    template = program.template()
    assert template["steps"] == [["link","Guide"],["history","back"],["history","forward"]]
    assert BrowserProgram.parse(BrowserProgram.render(template,[])) == program
    assert not BrowserProgram.render(dict(template,steps=[["history","back"]]),[])
    assert not BrowserProgram.render(dict(template,steps=[["link","Guide"],["history","evil"]]),[])
    rows = [dict(page(0),action="open"),dict(page(1,"guide"),action="click",kind="a",control="Guide",url_changed=True),
            dict(page(0),action="back",url_changed=True,history_matched=True),
            dict(page(1,"guide"),action="forward",url_changed=True,history_matched=True)]
    assert "guide" in program.report(rows)
    rows[2]["history_matched"] = False
    assert not program.report(rows)


def test_wait_for_text_is_desktop_only_and_bounded():
    assert "wait_for_text" not in BrowserParameters.model_fields
    assert DesktopBrowserParameters(action="click",wait_for_text="Finished").wait_for_text == "Finished"
    for value in ("","t"*161):
        with pytest.raises(ValueError):
            DesktopBrowserParameters(action="observe",wait_for_text=value)


def test_browser_log_refreshes_redaction_values_between_records(monkeypatch):
    from tcode_agent.runtime import telemetry

    read = telemetry._configured_secret_values
    calls = []

    def counted():
        calls.append(1)
        return read()

    monkeypatch.setattr(telemetry, "_configured_secret_values", counted)
    for secret in ("test-first-value", "test-second-value"):
        monkeypatch.setenv("TCODE_TEST_API_KEY", secret)
        payload = {"action":"click","controls":[{"text":secret,"apiKey":"hide","value":"Bearer abcd"},
                                                {"text":"password=hide","label":"OK"}],
                   "other":{secret:"field"}}
        cleaned = telemetry.redact_telemetry_value(payload)
        assert cleaned["action"] == "click" and cleaned["controls"][1]["label"] == "OK"
        assert cleaned["controls"][0]["apiKey"] == "<redacted>"
        assert cleaned["controls"][0]["value"] == "Bearer <redacted>"
        assert secret not in json.dumps(cleaned) and "hide" not in json.dumps(cleaned)
    assert len(calls) == 2
    assert telemetry.redact_telemetry_value({"a":[1,2,3]},list_limit=1)["a"] == [1,"...[2 more items]"]
    assert telemetry.redact_telemetry_value({"a":{"b":1}},depth_limit=1)["a"] == "<depth-limit>"


def test_repeated_browser_message_reuses_only_its_own_index(tmp_path, monkeypatch):
    store = store_sqlite.SessionSQLiteStore
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    store._create_schema(db,workdir=str(tmp_path))
    monkeypatch.setenv("TCODE_SESSION_REVISION_RETENTION","0")
    build = store_sqlite._build_message_search_document
    seen = []
    def track(message):
        seen.append(message["role"])
        return build(message)
    monkeypatch.setattr(store_sqlite,"_build_message_search_document",track)
    data = {"id":"s1","tenant_id":"tenant","user_id":"user","workspace_id":"workspace","messages":[
        {"role":"tool","tool_calls":[{"tool_name":"browser","output":"中文动态页面 running "*300}]}]}
    def save(value):
        seen.clear()
        store._upsert_locked(db,value,storage_workdir=str(tmp_path))
    def indexed(rev):
        return [tuple(row) for row in db.execute(
            """SELECT m.message_json,m.search_text,m.search_terms,c.chunk_order,c.chunk_text,c.search_terms
               FROM messages m JOIN message_search_chunks c ON c.message_id=m.id
               WHERE m.session_id='s1' AND m.message_order=0 AND m.session_revision=? AND c.session_revision=?
               ORDER BY c.chunk_order""",(rev,rev))]
    try:
        save(data)
        assert seen == ["tool"]
        original = indexed(1)
        assert len(original) > 1
        data["messages"].append({"role":"assistant","content":"next"})
        save(data)
        assert seen == ["assistant"] and indexed(2) == original
        save(dict(data,id="s2"))
        assert seen == ["tool","assistant"]
        changed = copy.deepcopy(data)
        changed["messages"][0]["tool_calls"][0]["output"] += " edited"
        save(changed)
        assert seen == ["tool","assistant"] and indexed(3) != original
        assert indexed(1) == indexed(2) == original
        db.execute("DELETE FROM message_search_chunks WHERE session_id='s1' AND session_revision=3")
        changed["messages"][-1]["content"] = "more"
        save(changed)
        assert seen == ["tool","assistant"] and indexed(4)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        db.close()
