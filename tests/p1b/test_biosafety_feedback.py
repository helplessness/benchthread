import sqlite3
from types import SimpleNamespace

from tcode_agent.governance import biosafety


def test_missing_assessment_does_not_offer_an_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(biosafety, 'load_biosafety_policy', lambda _: {'enabled': True})
    monkeypatch.setattr(biosafety, '_sensitive_tool_reason', lambda *args: 'test-policy')
    context = SimpleNamespace(extra={'control_workdir': str(tmp_path)}, session_id='review-test',
                              call_id='missing', messages=[])
    result = biosafety.evaluate_tool_call(tool_name='example', arguments={}, context=context)
    assert not result.allowed and result.action == 'block' and result.decision is None
    assert '工具未执行' in result.reason and '未发起人工审批' in result.reason
    with sqlite3.connect(biosafety.BiosafetyDecisionStore.db_path(str(tmp_path))) as db:
        assert db.execute('SELECT COUNT(*) FROM biosafety_decisions').fetchone() == (0,)
        assert db.execute('SELECT action, decision_id, reason FROM biosafety_tool_audit').fetchall() == [
            ('block', '', result.reason)
        ]
