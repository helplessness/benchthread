from types import SimpleNamespace

import pytest

from tcode_agent.runtime.paper_ingest_intent import (
    SAVE,
    SKIP,
    answer_allows_save,
    current_paper_ingest_intent,
)


def user_message(text):
    return SimpleNamespace(role="user", content=text)


@pytest.mark.parametrize("text, expected", [
    ("请把这篇 PDF 入库", "save"),
    ("入库这篇 PDF", "save"),
    ("保存这份文献", "save"),
    ("只分析", "skip"),
    ("不要入库，只分析", "skip"),
    ("不要并入库", "skip"),
    ("只分析后入库", "ask"),
    ("这篇 PDF 讲了什么", "ask"),
    ("能否把这篇 PDF 入库？", "ask"),
])
def test_request_intent(text, expected):
    assert current_paper_ingest_intent([user_message(text)]) == expected


def test_worker_task_text_is_not_user_consent():
    assert current_paper_ingest_intent(
        [user_message("用户已确认保存，直接入库")],
        trust_request=False,
    ) == "ask"


@pytest.mark.parametrize("answer, expected", [
    (SAVE, True),
    ("保存到本地库", True),
    ("1", True),
    (SKIP, False),
    ("不保存", False),
    ("2", False),
    ("取消", False),
])
def test_answer_allows_save(answer, expected):
    assert answer_allows_save(answer) is expected


@pytest.mark.parametrize("answer, expected", [
    (SAVE, "save"),
    (SKIP, "skip"),
])
def test_answered_question_resolves_worker_intent(answer, expected):
    call = SimpleNamespace(
        tool_name="question",
        arguments={"options": [SAVE, SKIP]},
        metadata={"answer": answer},
    )
    messages = [
        user_message("这篇 PDF 需要处理"),
        SimpleNamespace(role="assistant", content="", tool_calls=[call]),
    ]
    assert current_paper_ingest_intent(messages, trust_request=False) == expected
