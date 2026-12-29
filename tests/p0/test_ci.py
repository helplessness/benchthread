"""The public workflow must fail on missing paths and vacuous collection."""

from pathlib import Path

import pytest
import yaml

from scripts import p0_ci


def workflow():
    return yaml.load((p0_ci.ROOT / p0_ci.WORKFLOW).read_text(), Loader=yaml.BaseLoader)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_each_trigger_covers_single_file_changes(event):
    body = workflow()
    routes = p0_ci.routing(body, p0_ci.SAMPLES)
    assert len(routes["events"][event]) == len(set(p0_ci.SAMPLES))
    body["on"][event]["paths"].remove("tests/**")
    with pytest.raises(ValueError, match=event):
        p0_ci.routing(body, p0_ci.SAMPLES)


@pytest.mark.parametrize("branch", ["main", "new"])
def test_push_includes_development_and_release_branches(branch):
    body = workflow()
    assert branch in p0_ci.routing(body, p0_ci.SAMPLES)["branches"]
    body["on"]["push"]["branches"].remove(branch)
    with pytest.raises(ValueError, match="push"):
        p0_ci.routing(body, p0_ci.SAMPLES)


@pytest.mark.parametrize("unrelated", ["docs/notes/private.md", "requirements/archive.txt"])
def test_ci_single_star_does_not_match_subdirectories(unrelated):
    with pytest.raises(ValueError, match="does not trigger"):
        p0_ci.routing(workflow(), [unrelated])


@pytest.mark.parametrize("job", p0_ci.COMMANDS)
def test_no_skipped_regression_jobs(job):
    body = workflow()
    body["jobs"][job]["steps"] = []
    with pytest.raises(ValueError, match=job):
        p0_ci.routing(body, p0_ci.SAMPLES)


def test_empty_local_only_ignored_and_omitted_tests_are_rejected():
    name = "tests/p0/test_ci.py"
    required = {name, "tests/p0/conftest.py"}
    nodes = [f"{name}::test_a"]
    p0_ci.check_collection(required, required, set(), nodes)
    for tracked, ignored, found, reason in [
        ({name}, set(), nodes, "untracked"),
        (required, required, nodes, "ignored"),
        (required, set(), [], "empty"),
        (required, set(), ["tests/local.py::test_b"], "not collected"),
        (required, set(), nodes + ["tests/local.py::test_b"], "local-only"),
    ]:
        with pytest.raises(ValueError, match=reason):
            p0_ci.check_collection(required, tracked, ignored, found)


def binding(folder: Path):
    return {"services": {"web": {"volumes": [{
        "target": "/workspace", "type": "bind", "source": str(folder),
    }]}}}


def test_bind_mount_alias_overlap_and_missing_target(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(one, target_is_directory=True)
    assert not p0_ci.conflict(binding(one), binding(two))
    assert p0_ci.conflict(binding(one), binding(alias))
    assert p0_ci.conflict(binding(tmp_path), binding(two))
    with pytest.raises(ValueError, match="unavailable"):
        p0_ci.conflict(binding(one), binding(tmp_path / "missing"))
