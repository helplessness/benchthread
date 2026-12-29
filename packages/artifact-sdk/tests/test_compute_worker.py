"""Read-only receipts, native defaults and the execution fence for typed jobs."""
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, Field, model_validator

from tcode_artifacts import _job_store as receipts
from tcode_artifacts.compute import File, Tool, declaration
from tcode_artifacts.compute_worker import Worker
from tcode_artifacts.personal_tokens import PersonalTokens
from tcode_artifacts.space import Problem


def test_matching_hint_is_not_a_new_constraint_for_existing_declarations():
    def count(source: Path):
        return 1

    old = Tool(count, files={"source": File(extensions=(".txt",))})
    new = Tool(count, files={"source": File(extensions=(".txt",), enforce_extensions=True)})
    props = old.entry["inputSchema"]["properties"]["source"]
    assert "x-enforce-file-extensions" not in props
    assert new.entry["inputSchema"]["properties"]["source"] == {
        **props, "x-enforce-file-extensions": True,
    }
    assert old.required_formats == {} and new.required_formats == {"source": (".txt",)}
    with pytest.raises(ValueError):
        File(enforce_extensions=True)


def test_callable_summary_does_not_revise_execution_or_expand_internal_notes():
    def increment(value: int):
        """Add one to the input.

        Internal comment for maintainers.
        """
        return {"value": value + 1}

    first = declaration("counter", [Tool(increment, files={})], "rev")
    assert first["toolDescriptions"] == {"increment": "Add one to the input."}
    increment.__doc__ = None
    second = declaration("counter", [Tool(increment, files={})], "rev")
    assert first["tools"] == second["tools"] and "toolDescriptions" not in second


def recorded(worker, key, route="lab", owner=""):
    return receipts.record(worker.directory(route, owner), key)[0]


def echo(value: int, *, uppercase: bool = False):
    return dict(value=value, uppercase=uppercase)


def submit(worker, request, route="lab", owner=""):
    return worker.submit(route, owner, request, "echo", {"value": 0})["job_id"]


def test_cancel_and_repeated_lookup_never_start_work(tmp_path):
    worker = Worker(tmp_path / "jobs", "office", [Tool(echo, files={})], "1", stations={"lab": None})
    directory = worker.directory("lab", "")
    key = submit(worker, "a")
    for _ in range(3):
        assert submit(worker, "a") == key
        assert recorded(worker, key)["executions"] == 0
    with pytest.raises(Problem):
        worker.submit("lab", "", "a", "echo", {"value": 1})
    worker.cancel("lab", "", key)
    worker.step(directory)
    assert recorded(worker, key)["status"] == "cancelled"
    assert recorded(worker, key)["executions"] == 0
    key = submit(worker, "b")
    worker.step(directory)
    worker.step(directory)
    assert worker.cancel("lab", "", key)["status"] == "completed"
    assert recorded(worker, key)["executions"] == 1


def test_removing_route_prevents_queued_json_job(tmp_path):
    worker = Worker(tmp_path / "jobs", "office", [Tool(echo, files={})], "1", stations={"lab": None})
    key = submit(worker, "a")
    worker.stations.clear()
    worker.step(worker.directory("lab", ""))
    worker.stations["lab"] = None
    worker.step(worker.directory("lab", ""))
    row = recorded(worker, key)
    assert row["status"] == "unknown" and row["executions"] == 0


@pytest.mark.parametrize("action", ["rotate", "revoke", "revoke-compute"])
def test_json_job_checks_original_compute_authority(tmp_path, action):
    tokens = PersonalTokens(tmp_path / "accounts")
    token = tokens.manage("issue", "member")
    owner = tokens.owner(token)
    tokens.manage("grant-compute", "member")
    worker = Worker(tmp_path / "jobs", "office", [Tool(echo, files={})], "1",
                    personal=SimpleNamespace(tokens=tokens))
    key = submit(worker, "a", "", owner)
    tokens.manage(action, "member")
    if action == "revoke":
        tokens.manage("rotate", "member")
    tokens.manage("grant-compute", "member")
    worker.step(worker.directory("", owner))
    row = recorded(worker, key, "", owner)
    assert row["status"] == ("completed" if action == "rotate" else "unknown")
    assert row["executions"] == (1 if action == "rotate" else 0)
    fresh = submit(worker, "b", "", owner)
    worker.step(worker.directory("", owner))
    assert recorded(worker, fresh, "", owner)["status"] == "completed"


def test_lost_invocation_cannot_be_replayed_even_on_restart(tmp_path):
    method = Tool(echo, files={})
    worker = Worker(tmp_path / "jobs", "office", [method], "1", stations={"lab": None})
    directory = worker.directory("lab", "")
    key = submit(worker, "a")
    with receipts.database(directory) as db:
        db.execute("UPDATE jobs SET status='computing' WHERE id=?", (key,))
        db.execute("UPDATE activity SET executions=1 WHERE id=?", (key,))
    with worker.running():
        assert recorded(worker, key)["status"] == "unknown"
        with pytest.raises(OSError), worker.running():
            pytest.fail("exclusive lock not held")
    assert submit(worker, "a") == key
    worker.step(directory)
    assert recorded(worker, key)["executions"] == 1


def test_new_deployment_cannot_adopt_old_invocation(tmp_path):
    method = Tool(echo, files={})
    directory = tmp_path / "jobs"
    old = Worker(directory, "office", [method], "1", stations={"lab": None})
    key = submit(old, "a")
    new = Worker(directory, "office", [method], "2", stations={"lab": None})
    new.step(new.directory("lab", ""))
    assert recorded(new, key)["status"] == "unknown"
    assert recorded(new, key)["executions"] == 0


def test_file_default_factory_cannot_supply_a_server_path():
    class Parameters(BaseModel):
        document: Path = Field(default_factory=lambda: Path("unapproved"))

    def process(input_config: Parameters):
        raise AssertionError("must not execute")

    with pytest.raises(ValueError, match="file default"):
        Tool(process, files={"document": File()})


def test_declared_paths_use_the_native_shape_and_json_remains_literal(tmp_path):
    def inspect_paths(source: list[Path] | None = None, *, options: dict | None = None):
        return {"names": [p.name for p in source or []], "options": options}

    method = Tool(inspect_paths, files={"source": File()})
    values = dict(source=[str(tmp_path / "a"), str(tmp_path / "b")],
                  options={"source": "not a file", "flags": [None, 0, False, []]})
    assert method.bind(values, None)() == {"names": ["a", "b"], "options": values["options"]}
    assert method.bind({}, None)() == {"names": [], "options": None}
    assert isinstance(values["source"][0], str)


def test_native_enum_and_nested_parameters_without_materializing_omissions(tmp_path):
    class Direction(str, Enum):
        left = "left"
        right = "right"

    class Style(BaseModel):
        digits: list[int]

    sentinel = []
    observed = []

    def arrange(style: Style, direction: Direction, *, flags: list[bool] = sentinel):
        observed.append((style.digits, direction.value, flags is sentinel))
        return {"ready": True}

    worker = Worker(tmp_path / "jobs", "office", [Tool(arrange, files={})], "1", stations={"lab": None})
    args = dict(style={"digits": [0, 3]}, direction="right")
    for request, values in (("x", args), ("y", {**args, "flags": []})):
        key = worker.submit("lab", "", request, "arrange", values)["job_id"]
        worker.step(worker.directory("lab", ""))
        assert recorded(worker, key)["status"] == "completed"
    assert observed == [([0, 3], "right", True), ([0, 3], "right", False)]


def test_native_validation_failure_is_not_an_unknown_or_a_computation(tmp_path):
    validations = []
    calls = []

    class Bounds(BaseModel):
        lo: int
        hi: int

        @model_validator(mode="after")
        def ordered(self):
            validations.append((self.lo, self.hi))
            if self.hi <= self.lo:
                raise ValueError("private check details")
            return self

    def interval(input_config: Bounds):
        calls.append(input_config)
        return {"ok": True}

    worker = Worker(tmp_path / "jobs", "office", [Tool(interval, files={})], "1", stations={"lab": None})
    for k in (0, 1):
        key = worker.submit("lab", "", str(k), "interval", {"lo": 0, "hi": k})["job_id"]
        for _ in range(2):
            worker.step(worker.directory("lab", ""))
        info = recorded(worker, key)
        assert info["status"] == ("completed" if k else "failed")
        assert info["executions"] == k
        if not k:
            assert info["reason_code"] == "invalid_arguments"
        assert "private check" not in str(info)
    assert validations == [(0, 0), (0, 1)]
    assert len(calls) == 1 and calls[0].hi == 1


def test_undeclared_and_nested_host_paths_must_not_become_json_parameters():
    def file_tool(paths: list[Path]):
        raise AssertionError("not executed")

    class Input(BaseModel):
        source: Path

    def nested_tool(info: Input):
        raise AssertionError("not executed")

    for fn in (file_tool, nested_tool):
        with pytest.raises(ValueError, match="file declaration"):
            Tool(fn, files={})


def test_aliases_cannot_drop_declared_values_or_redirect_a_file(tmp_path):
    class Nested(BaseModel):
        skip: bool = Field(True, alias="skipAlias")

    class Args(BaseModel):
        source: Path = Field(alias="aliasPath")
        depth: int = Field(4, alias="defaultDepth")
        sub: Nested

    def render(input_config: Args):
        return dict(name=input_config.source.name, depth=input_config.depth, skip=input_config.sub.skip)

    tool = Tool(render, files={"source": File()})
    assert set(tool.entry["inputSchema"]["properties"]) == {"source", "depth", "sub"}
    source = {"kind": "artifact", "artifact_id": "item"}
    tool.validate(dict(source=source, sub={"skip": False}, depth=0), station=False)
    assert tool.bind(dict(source=str(tmp_path / "note"), depth=0, sub={"skip": False}), None)() == {
        "name": "note", "depth": 0, "skip": False}
    with pytest.raises(ValueError):
        tool.validate(dict(aliasPath="path", source=source, sub={}), station=False)


def test_unknown_fields_and_native_branches_report_a_safe_location():
    class Args(BaseModel):
        title: str | None = None
        total: int | None = None
        model_config = {"json_schema_extra": {"oneOf": [{"required": ["title"]}, {"required": ["total"]}]}}

    def plain(input_config: Args):
        return {}

    tool = Tool(plain, files={})
    for value, fields in [({}, "title.*total"), ({"title": "secret", "total": 0}, "title.*total"),
                          ({"total": 0, "typo": "secret"}, "typo")]:
        with pytest.raises(ValueError, match=fields) as exc:
            tool.validate(value, station=True)
        assert "secret" not in str(exc.value)


def test_reordering_or_removing_methods_does_not_reassign_pending_or_completed_work(tmp_path):
    def second(words: list[str]):
        return {"words": words}

    first, last = Tool(echo, files={}), Tool(second, files={})
    root = tmp_path / "jobs"
    def start(tools):
        return Worker(root, "office", tools, "same", stations={"lab": None})

    worker = start([first])
    key = submit(worker, "held")
    worker = start([last, first])
    worker.step(worker.directory("lab", ""))
    assert recorded(worker, key)["status"] == "completed"
    for value in ([first, last], [last], [first]):
        restarted = start(value)
        assert submit(restarted, "held") == key
        assert recorded(restarted, key)["executions"] == 1
        with pytest.raises(Problem):
            restarted.submit("lab", "", "held", "second", {"words": []})
    with pytest.raises(Problem):
        restarted.submit("lab", "", "other", "second", {"words": []})
