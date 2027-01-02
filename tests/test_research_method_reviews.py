"""Q09/E11 the independent pass, recommendation and draft are deliberately separate."""

from test_research_runtime import lab_account as lab_account, ok


def topic(s, index, *, secondary=False, reported=None, size=None):
    scope = f"trial-{index}-" + ("test" if secondary else "first")
    n = 40 + index if size is None else size
    rule = dict(
        type="paired_count",
        sample_id=scope,
        label_version="v1",
        same_samples=True,
        disjoint=True,
        # Distinct observations may share a design. Renaming an identical
        # (n, a, b) would correctly count as a replay of one family.
        groups=[dict(group="cases", n=n, a=22 + int(secondary),
                     b=20 + int(secondary) + (index - 1 if size else 0))],
        threshold=9 if reported is None else reported,
    )
    saved = ok(
        s.api.post(
            s.url + "/questions",
            json=dict(operation_id=scope, text="检查筛选界限", purpose="是否继续", revisit_when=rule),
        )
    )
    return dict(name=scope, qid=saved["question"]["question_id"], index=index, n=n, rule=rule)


def submit(s, q, count, **extra):
    data = dict(
        operation_id="save-" + q["name"],
        kind="paired_count",
        question_id=q["qid"],
        source=q["name"],
        count=count,
        sample_id=q["name"],
        label_version="v1",
        intent="evaluate",
        expected_revision=1,
    )
    return ok(s.api.post(s.url + "/decision-inputs", json={**data, **extra}))


def inspect(s, q):
    return ok(s.api.get(s.url + "/method-reviews", params={"question_id": q["qid"]}))


def command(s, q, step, code=200, **extra):
    req = dict(
        operation_id=step + q["name"], expected_revision=1, question_id=q["qid"], step=step, confirm=True
    )
    res = s.api.post(s.url + "/method-reviews", json={**req, **extra})
    assert res.status_code == code, res.text
    if code == 200:
        return res.json()["record"]


def commit(s, q, *, origin="observed", choice="sample_details"):
    first = command(s, q, "review")
    assert first["result"] == "agree" and first["opinion"]["cost"] == 1 and first["opinion"]["eligible"]
    picked = command(s, q, "adopt", review_id=first["note_id"], before=choice, data_kind=origin)
    assert picked["adopted"] and picked["delivered"] and picked["before"] == choice
    active = submit(s, q, 12)["input_id"]
    assert inspect(s, q)["ready"]["input_id"] == active
    lock = command(s, q, "lock", input_id=active)
    assert lock["expected"] == "CONTINUE" and lock["input_id"] == active and lock["values"] == 1
    return active


def transfer(s, i, *, origin="observed", result=14, choice="sample_details", size=None):
    q = topic(s, i, size=size)
    commit(s, q, origin=origin, choice=choice)
    ref = topic(s, i, secondary=True, size=size)
    held = submit(s, ref, result)["input_id"]
    entry = inspect(s, q)
    assert entry["holdout"]["input_id"] == held
    proof = command(s, q, "validate", input_id=held, data_kind=origin)
    assert proof == command(s, q, "validate", input_id=held, data_kind=origin)
    assert proof["passed"] == (result >= 9) and not proof["verified_effect"]
    return q, ref, held


def test_E11_independent_validation_required_then_only_inert_draft_and_retire_on_correction(lab_account):
    # Synthetic accounts drive the code branch for user-confirmed observations. No production data.
    s = lab_account
    new = topic(s, 10)
    for i in range(6):
        assert not inspect(s, new)["recommend"]
        q, ref, held = transfer(s, i)
    final = inspect(s, new)
    assert final["summary"]["verified"] == 6 and final["recommend"] and not final["summary"]["scientific_gain"]
    outline = command(s, new, "draft")
    assert outline["state"] == "review_only" and outline["steps"] and len(outline["basis"]) == 6
    assert not outline["executable"] and not outline["installed"]
    assert "tool" not in outline and "script" not in outline and not list(s.folder.rglob("SKILL.md"))
    assert outline == inspect(s, new)["draft"]
    submit(s, ref, 10, source="修订", operation_id="revise", supersedes_id=held, reason="correction")
    latest = inspect(s, new)
    assert latest["summary"]["inactive"] == 1 and not latest["recommend"] and not latest["draft"]
    assert inspect(s, q)["retired"]
    command(s, new, "draft", 409, operation_id="later")
