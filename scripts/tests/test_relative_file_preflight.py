from tcode_agent.runtime import preflight


def test_handoff_relative_text_input_must_exist_inside_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "create_provider", lambda **_: object())
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "sample.txt").write_text("inside")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (root / "link.txt").symlink_to(outside)
    def check(name):
        return preflight.run_preflight_checks(worker_name="paper_library_retriever",
            task_prompt=f"核对原文：`{name}`", workdir=str(root))
    assert check("sample.txt")["status"] == "pass"
    (root / "morning sample.txt").touch()
    assert check("morning sample.txt")["status"] == "pass"
    assert check("missing sample.txt")["status"] == "blocked"
    for name in ("sample", "missing.txt", "link.txt", "../outside.txt"):
        result = check(name)
        assert result["status"] == "blocked"
        assert "原文件路径" in result["next_action"]


def test_wiki_handoff_preserves_complete_filename(tmp_path, monkeypatch):
    from pathlib import Path
    from plugins.paper_research_workflow.plugin import _wiki_file_reference
    monkeypatch.setattr(preflight, "create_provider", lambda **_: object())
    (tmp_path / "survey.txt").touch()
    name = Path('上午 "east" survey.txt')
    (tmp_path / name).touch()
    def status(path):
        return preflight.run_preflight_checks(worker_name="paper_library_retriever",
            task_prompt=_wiki_file_reference(path), workdir=str(tmp_path))["status"]
    assert status(name) == "pass"
    assert status(Path("missing survey.txt")) == "blocked"
