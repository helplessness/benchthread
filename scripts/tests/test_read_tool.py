import asyncio

from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.inspect_file import InspectFileTool
from tcode_agent.tools.builtin.read import ReadTool


def test_small_page_guard_retains_recent_cursors(tmp_path, monkeypatch):
    monkeypatch.setattr("tcode_agent.runtime.sandbox.base.file_isolation_enabled", lambda: False)
    monkeypatch.setenv("TCODE_READ_MAX_CONSECUTIVE_SMALL_PAGES", "2")
    read = ReadTool()
    monkeypatch.setattr(read, "PAGINATION_STATE_LIMIT", 2)
    (tmp_path / "sample.txt").write_text("one\ntwo\nthree\nfour\nfive\n", encoding="utf-8")

    async def page(session, offset):
        context = ToolContext(session, "message", "build", None, extra={"workdir": str(tmp_path)})
        return await read.execute({"filePath": "sample.txt", "limit": 1, "offset": offset}, context)

    async def scenario():
        assert (await page("first", 1)).metadata["nextOffset"] == 2
        assert (await page("second", 1)).metadata["nextOffset"] == 2
        assert (await page("first", 2)).metadata["nextOffset"] == 3
        assert (await page("third", 1)).metadata["nextOffset"] == 2
        guarded = await page("first", 3)
        assert guarded.metadata["read_pagination_guard"]
        assert guarded.metadata["consecutiveSmallPageReads"] == 3
        assert (await page("second", 2)).metadata["nextOffset"] == 3
        assert (await page("second", 3)).metadata["nextOffset"] == 4

    asyncio.run(scenario())


def test_read_and_inspect_share_configured_sample_limits(tmp_path, monkeypatch):
    monkeypatch.setattr("tcode_agent.runtime.sandbox.base.file_isolation_enabled", lambda: False)
    monkeypatch.setenv("TCODE_FILE_PREFLIGHT_ENABLED", "1")
    monkeypatch.setenv("TCODE_FILE_PREFLIGHT_HEAD_BYTES", "600")
    monkeypatch.setenv("TCODE_FILE_PREFLIGHT_TAIL_BYTES", "128")
    monkeypatch.setenv("TCODE_FILE_PREFLIGHT_PREVIEW_CHARS", "300")
    monkeypatch.setenv("TCODE_FILE_PREFLIGHT_THRESHOLD_BYTES", "1024")
    (tmp_path / "sample.txt").write_text("sample line\n" * 200, encoding="utf-8")
    context = ToolContext("session", "message", "build", None, extra={"workdir": str(tmp_path)})
    args = {"filePath": "sample.txt"}

    async def scenario():
        read = await ReadTool().execute(args, context)
        inspect = await InspectFileTool().execute({**args, "headBytes": 1024}, context)
        assert not read.error and not inspect.error
        details = read.metadata["inspection"]
        assert details == inspect.metadata["inspection"]
        assert details["largeFile"]
        assert details["sample"] == {
            "headBytes": 600, "tailBytes": 128, "previewChars": 300, "truncated": True,
        }
        smaller = await InspectFileTool().execute({**args, "headBytes": 512, "tailBytes": 0}, context)
        assert not smaller.error
        sample = smaller.metadata["inspection"]["sample"]
        assert (sample["headBytes"], sample["tailBytes"]) == (512, 0)

    asyncio.run(scenario())
