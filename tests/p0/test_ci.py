"""The public workflow must fail on missing paths and vacuous collection."""

import tomllib
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from scripts import p0_ci
from scripts.public_policy import LOCAL_STUDY_TESTS


@pytest.fixture(scope="module")
def workflow():
    return yaml.load((p0_ci.ROOT / p0_ci.WORKFLOW).read_text(), Loader=yaml.BaseLoader)


@pytest.fixture(scope="module")
def routes(workflow):
    assert not [path for path in p0_ci.SAMPLES if not (p0_ci.ROOT / path).is_file()]
    return p0_ci.routing(workflow, p0_ci.SAMPLES)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_each_trigger_covers_single_file_changes(workflow, routes, event):
    assert len(routes["events"][event]) == len(set(p0_ci.SAMPLES))
    body = deepcopy(workflow)
    body["on"][event]["paths"].remove("tests/**")
    with pytest.raises(ValueError, match=event):
        p0_ci.routing(body, p0_ci.SAMPLES)


def test_public_pytest_paths_exclude_local_studies():
    config = tomllib.loads((p0_ci.ROOT / "pyproject.toml").read_text())
    paths = config["tool"]["pytest"]["ini_options"]["testpaths"] + p0_ci.acceptance_paths()
    for local in LOCAL_STUDY_TESTS:
        assert not any(Path(local).is_relative_to(path) for path in paths), local


def test_empty_local_only_ignored_and_omitted_tests_are_rejected():
    name = "tests/p0/test_ci.py"
    required = {name, "tests/p0/conftest.py", "scripts/dshlib/test_runner.py"}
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
