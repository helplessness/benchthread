"""Keep a continuation bound to its original request."""
from types import SimpleNamespace

import pytest

from tcode_agent.research.continuation_store import research_inputs
from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
from tcode_agent.research.topic_store import ResearchTopicStore as Topics


def make_project(opts, title="仪器"):
    project = Topics.ensure_project(title=title, **opts)[0].research_id
    h = Experiments.create_hypothesis(research_id=project, statement="漂移", **opts)
    Experiments.set_hypothesis_status(h.hypothesis_id, "approved", **opts)
    return project, h.hypothesis_id


def test_B09_exact_request_binding():
    for contract, field in (({"required": [{"name": "custom", "source": "user_request"}]}, "custom"),
                            ({"optional": ["natural_language_request"]}, "natural_language_request")):
        text = "原始文本  \n"
        seed = SimpleNamespace(input_payload={field: text}, metadata={})
        for name in ("H1", "H2", "H1"):
            hypothesis = dict(hypothesis_id=name, revision=1, statement=name, rationale="", test_plan="", falsification_condition="")
            inputs, original = research_inputs(seed, hypothesis, contract)
            assert original == text and inputs[field].startswith(text)
            assert inputs[field].count("[研究实验约束]") == 1 and "假设：" + name in inputs[field]
            seed = SimpleNamespace(input_payload=inputs, metadata={"research_base_request": original})
        with pytest.raises(ValueError, match="binding"):
            research_inputs(seed, hypothesis, {})
