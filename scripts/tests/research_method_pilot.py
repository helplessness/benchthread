"""Isolated engineering holdout. See the R5–R8 report for the two-stage invocation.

Only the standard library and the listed local dependency sources are read.
Nothing from those sources is imported or sent. Counts measure the two real
classifiers below, not the quality of an LLM or any user research.
"""

from __future__ import annotations

import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sysconfig
import time
import warnings


SIZES = (64, 72, 80, 88, 96, 104)
LIMIT = 9
LABEL = "python-module-docstring/1"
PACKAGES = ("pygments", "pydantic", "fastapi", "starlette", "anyio", "httpx", "httpcore", "_pytest", "numpy")
ROOT = Path(os.environ["RESEARCH_METHOD_PILOT"])


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, obj):
    with (ROOT / path).open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, ensure_ascii=False, sort_keys=True)
        stream.write("\n")


def register():
    """Freeze source hashes and splits before measuring either method."""
    ROOT.mkdir(mode=0o700)
    seen, corpora = set(), {}
    for name in ("stdlib", "purelib"):
        root = Path(sysconfig.get_path(name))
        dirs = [root] if name == "stdlib" else [root / sub for sub in PACKAGES]
        unique = {}
        for folder in dirs:
            for path in sorted(folder.rglob("*.py")):
                local = path.relative_to(root)
                if (
                    {"site-packages", "dist-packages", "test", "tests", "__pycache__"} & set(local.parts)
                    or not path.is_file()
                    or path.resolve() != root.resolve() / local
                    or not 80 <= path.stat().st_size <= 500000
                ):
                    continue
                key = sha(path.read_bytes())
                if key in seen:
                    continue
                seen.add(key)
                unique[key] = str(local)
        keys = sorted(unique, key=lambda k: sha(("paired-evidence/1/" + k).encode()))
        if len(keys) < sum(SIZES):
            raise ValueError(f"Insufficient public modules in {name}: {len(keys)}")
        corpora[name] = [dict(key=k, file=unique[k]) for k in keys[: sum(SIZES)]]
    write(
        "protocol.json",
        dict(
            t=time.time(),
            script=sha(Path(__file__).read_bytes()),
            data=corpora,
            target=LABEL,
            sizes=SIZES,
            threshold=LIMIT,
            primary="agreement of the pre-locked threshold action",
            exclusions="No replacement. Retain sufficient, ineligible, missing and failed pairs separately.",
            prediction="The next batch will give the same stop/continue action as the original batch.",
            comparison="count requested once vs two binary judgments per module. No claim about human time.",
        ),
    )
    print(
        "Registered",
        len(seen),
        "distinct modules,",
        sum(SIZES),
        "per cohort,",
        sha((ROOT / "protocol.json").read_bytes()),
    )


def readings(name, files):
    root = Path(sysconfig.get_path(name))
    marker = b'"' * 3
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        for row in files:
            path = root / row["file"]
            if path.resolve() != root.resolve() / row["file"] or not path.resolve().is_relative_to(
                root.resolve()
            ):
                raise ValueError("source moved")
            source = path.read_bytes()
            assert sha(source) == row["key"]
            # CPython's parser is the reference. Never import any candidate.
            truth = ast.get_docstring(ast.parse(source), clean=False) is not None
            yield ((marker in source) == truth, (marker in b"\n".join(source.splitlines()[:12])) == truth)


def totals(name, files):
    # Only marginal counts are exposed during the pre-measurement step.
    return dict(
        n=len(files),
        a=sum(a for a, _ in readings(name, files)),
        b=sum(b for _, b in readings(name, files)),
        group="modules",
    )


def threshold(count):
    return "CONTINUE" if count >= LIMIT else "STOP"


if __name__ == "__main__":
    register()
else:
    from test_research_method_reviews import inspect, command, submit
    from test_research_runtime import lab_account as lab_account, ok


def test_E11_transfer_on_local_dependency_files(lab_account):
    s = lab_account
    path = ROOT / "protocol.json"
    spec = json.loads(path.read_text(encoding="utf8"))
    assert spec["script"] == sha(Path(__file__).read_bytes())
    assert spec["target"] == LABEL and spec["threshold"] == LIMIT and spec["sizes"] == list(SIZES)
    release = sha(path.read_bytes())
    assert len({r["key"] for group in spec["data"].values() for r in group}) == 2 * sum(SIZES)

    def topic(name, files):
        label = name + "-" + str(len(files)) + "-" + release[:12]
        g = totals(name, files)
        rule = dict(
            type="paired_count",
            groups=[g],
            threshold=LIMIT,
            sample_id=label,
            label_version=LABEL,
            same_samples=True,
            disjoint=True,
        )
        response = ok(
            s.api.post(
                s.url + "/questions",
                json=dict(
                    operation_id=label,
                    text="限定前十二行是否纠正足够多的模块说明误判？",
                    purpose="是否继续评估",
                    revisit_when=rule,
                ),
            )
        )
        return dict(name=label, qid=response["question"]["question_id"], g=g, source=name)

    def measure(q, files, persist):
        raw = Counter(readings(q["source"], files))
        count = raw[False, True]
        assert sum(raw.values()) == q["g"]["n"]
        assert raw[True, False] + raw[True, True] == q["g"]["a"]
        assert count + raw[True, True] == q["g"]["b"]
        q.update(count=count, desired=threshold(count), both_correct=raw[True, True])
        if persist:
            q["input_id"] = submit(s, q, count, label_version=LABEL)["input_id"]

    outcomes = []
    offset = 0
    for size in SIZES:
        alpha, beta = [spec["data"][c][offset : offset + size] for c in ("stdlib", "purelib")]
        offset += size
        first = topic("stdlib", alpha)
        initial = command(s, first, "review")
        pre = initial["opinion"]
        assert initial["result"] == "agree"
        eligible = pre["eligible"]
        if eligible:
            assert pre["method"]["check"] == "paired_count"
            proof = command(
                s, first, "adopt", review_id=initial["note_id"], data_kind="observed", before="sample_details"
            )
            assert proof["adopted"] and proof["before_values"] == 2 * size
        else:
            assert pre["method"]["reason"] == "sufficient"
            assert not inspect(s, first)["trial"]
        measure(first, alpha, eligible)
        if eligible:
            claim = command(s, first, "lock", input_id=first["input_id"])
            assert claim["expected"] == first["desired"] and claim["values"] == 1
        else:
            assert pre["action"] == first["desired"]
        locked = time.time()
        print(
            json.dumps(dict(locked=locked, size=size, eligible=eligible, expected=first["desired"])), flush=True
        )
        other = topic("purelib", beta)
        measure(other, beta, eligible)
        row = dict(
            n=size,
            eligible=eligible,
            first=first,
            observed=other,
            lock=locked,
            matched=first["desired"] == other["desired"],
            finished=time.time(),
        )
        if eligible:
            paired = inspect(s, first)
            if paired["holdout"]:
                assert paired["holdout"]["input_id"] == other["input_id"]
                actual = command(s, first, "validate", input_id=other["input_id"], data_kind="observed")
                assert actual["passed"] == row["matched"] and not actual["verified_effect"]
                row["recorded"] = "matched" if actual["passed"] else "mismatch"
            else:
                assert first["g"] == other["g"]
                row["recorded"] = "duplicate_summary"
        else:
            row["recorded"] = "sufficient"
        outcomes.append(row)
    report = inspect(s, first)
    assert not s.account.view()["entries"]
    assert not list((s.folder / ".tcode/workflow/runs").glob("*.json"))
    write(
        "transfer.json",
        dict(
            protocol=release,
            results=outcomes,
            summary=report["summary"],
            scope="engineering measurement only",
            model_calls=0,
            executions=0,
        ),
    )
    print(dict(Counter(item["recorded"] for item in outcomes)), report["summary"])
