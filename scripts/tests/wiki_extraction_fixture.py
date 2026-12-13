"""Run the real generic extraction, review, Evidence and export routes."""

import asyncio
import importlib
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException

from tcode_agent.server import paper_library_api, wiki_api
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def seed_reader(store):
    """Run the reader acceptance checks without importing a PDF or a user library."""
    for kind in ("gene", "method", "mutation", "paper", "protein", "compound"):
        store.save_page({"title": f"类型示例 {kind}", "page_type": kind,
                         "canonical_key": f"{kind}:sample"}, actor="fixture")
    target = store.save_page({
        "title": "后续条目", "canonical_key": "reading:next", "aliases": ["EP-2", "重名"],
        "content": "相关页面：目标条目。",
    }, actor="fixture")
    store.save_page({
        "title": "另一条目", "canonical_key": "reading:another", "aliases": ["重名"],
        "claims": [{"statement": "这里介绍另一条目。"}, {"statement": "再次提及另一条目。"}],
    }, actor="fixture")
    store.save_page({
        "title": "目标条目", "canonical_key": "reading:main",
        "summary": "目标条目参见后续条目。重名和未创建条目应保持为普通文本。",
        "content": (
            "目标条目参见后续条目。重名和未创建条目应保持为普通文本。\n\n"
            f"后续条目和[已指定目标](wiki:{target['page_id']})。\n\n"
            "正文：ＥＰ-２ 和 **后续条目**，`EP-2`，[网页](https://example.com/EP-2)，"
            "[已失效](wiki:missing)。\n\n## 综合结论\n\n- 另一条目还提到了后续条目。"
        ),
        "claims": [
            {"statement": f"资料段落 {index}：用于验证从长页面返回时的滚动位置。"}
            for index in range(1, 24)
        ] + [{"statement": "另一条目还提到了后续条目。"}, {
            "statement": "这是一条已经发布的基础知识。", "origin": "model_background",
            "scope": {"source_kind": "model_knowledge", "entity_section": "基础知识",
                      "profile_fields": {"类别": "示例资料"}},
        }],
    }, actor="fixture")

    async def test_background(workdir, items, *, strict):
        await asyncio.sleep(0.15)
        return [{"key": items[0]["key"], "entries": [
            {"statement": "这条新建议仍然需要人工确认。", "fields": {}, "confidence": "high"},
        ]}]

    importlib.import_module(paper_wiki_module().__name__ + ".background").generate_background = test_background


def main():
    import uvicorn

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    with TemporaryDirectory(prefix="tcode-extraction-") as directory:
        root = Path(directory)
        # The real type-deletion route also revokes grants in a separate database.
        os.environ["TCODE_WORKDIR"] = directory
        os.environ["TCODE_WIKI_SHARES_DB"] = str(root / "fixture-shares.sqlite3")
        store = paper_wiki_module().PaperWikiStore(
            library_root=root / "library", workdir=directory, vector_search_enabled=False,
        )
        if os.environ.get("TCODE_WIKI_FIXTURE_READER") == "1":
            seed_reader(store)
            if os.environ.get("TCODE_WIKI_FIXTURE_SOURCES") == "1":
                from .wiki_reader_sources import seed_sources
                seed_sources(store)
        owner = SimpleNamespace(user_id="fixture", workspace_id="fixture", tenant_id="fixture")
        access = SimpleNamespace(store=store, scope=None, read_only=False, owner_context=owner)

        def resolve(request, workspace_id="", **kwargs):
            if workspace_id not in {"", "fixture"} or kwargs.get("source_id"):
                raise HTTPException(403, "Fixture workspace only")
            return access

        wiki_api._paper_wiki_access_for_request = resolve
        wiki_api._paper_wiki_store_for_request = (
            lambda request, workspace_id="", **kwargs: (resolve(request, workspace_id).store, owner)
        )
        wiki_api._paper_wiki_plugin_config = lambda workdir: {
            "__plugin_enabled__": True, "library_wiki_markdown_sync_enabled": False,
        }
        paper_library_api._store_for_request = lambda request, workspace_id: (
            paper_library_api._PaperLibraryReader(resolve(request, workspace_id).store.library_root),
            root,
            True,
        )
        app = FastAPI()

        @app.get("/api/paper-wiki/test-extraction-fixture")
        def extraction_fixture():
            return {"temporary": True, "isolated_shares": True}

        if os.environ.get("TCODE_WIKI_FIXTURE_MATERIALS") == "1":
            from .wiki_materials_fixture import seed_materials
            from tcode_agent.server import wiki_review

            proposal = seed_materials(store)

            async def suggest(store, request, *, attribution=False):
                assert attribution and not any(o["title"] == "样品 A" for o in request["choices"])
                return {"index": next(o["index"] for o in request["choices"] if o["title"] == "薄膜样品"),
                        "reason": "测试建议，须人工核对样品。"}

            wiki_review.judge = suggest

            @app.get("/api/paper-wiki/test-materials-fixture")
            def materials_fixture():
                return {"temporary": True, "model": "stub", "proposal_id": proposal["proposal_id"]}

        if os.environ.get("TCODE_WIKI_FIXTURE_READER") == "1":
            @app.get("/api/paper-wiki/test-reader-fixture")
            def reader_fixture():
                return {"temporary": True, "model": "stub"}

        @app.get("/api/paper-wiki/shared-sources")
        def sources():
            return {"sources": []}

        app.include_router(wiki_api.router)
        app.include_router(paper_library_api.router)
        uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("TCODE_WIKI_FIXTURE_PORT", "8091")))


if __name__ == "__main__":
    main()
