"""K01/K10. Configuration, real startup scanners and synthetic recovery points."""

from __future__ import annotations

from tcode_agent.research import load_research_settings as settings

FLAGS = {
    "ENABLED": "000000", "JOURNAL_ENABLED": "000000", "ATTRIBUTION_ENABLED": "000000",
    "ATTRIBUTION_SHADOW_MODE": "000000", "ACTIVITIES_ENABLED": "101111",
    "EXPERIENCE_PROJECTION_ENABLED": "101111", "TOPICS_ENABLED": "010000",
    "EPISODES_ENABLED": "110000", "KNOWLEDGE_LINKS_ENABLED": "110001",
    "PACK_ENABLED": "111001", "PACK_IMPORT_ENABLED": "111101",
    "CHECKPOINTS_ENABLED": "111110", "RESUME_CONTEXT_ENABLED": "111110",
}


def flags():
    config = settings()
    fields = ("topics", "experience_projection", "knowledge_links", "research_pack",
              "research_pack_import", "resume_context")
    return "".join("1" if getattr(config, field + "_active") else "0" for field in fields)


def test_k01_configuration_reference_and_removing_each_dependency(station, monkeypatch):
    assert flags() == "000000"
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "true")
    assert flags() == "000000"
    for name in FLAGS:
        monkeypatch.setenv("TCODE_RESEARCH_" + name, "true")
    assert flags() == "111111"
    for name, expected in FLAGS.items():
        with monkeypatch.context() as one:
            one.setenv("TCODE_RESEARCH_" + name, "false")
            assert flags() == expected, name
        assert flags() == "111111"
    assert not station.exists()
