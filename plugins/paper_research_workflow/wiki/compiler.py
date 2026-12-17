from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

from .text_safety_bridge import (
    find_valid_mutations,
    is_valid_mutation,
    strip_pdf_control_codes,
)

from .store import PaperWikiStore, _slug
from .provenance import ensure_references
from .entity_extraction import add_entity_findings, extract_entity_operations


SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;。！？])\s+")
SENTENCE_ABBREVIATION_RE = re.compile(
    r"\b(?:fig|figs|eq|eqs|ref|refs|dr|mr|mrs|ms|vs|al)\.",
    re.IGNORECASE,
)
RESULT_HINTS = (
    "activity",
    "affinity",
    "best mutant",
    "catalytic",
    "compared",
    "conversion",
    "decreased",
    "enhanced",
    "impaired",
    "increased",
    "inactive",
    "kcat",
    "kinetic",
    "km",
    "reached",
    "reduced",
    "showed",
    "titer",
    "yield",
    "活性",
    "产量",
    "提高",
    "降低",
)


class PaperWikiCompiler:
    """从文献库记录构建可审查、可追溯的 Wiki 提案。

    编译器严格受证据约束。Agent 可以通过同一提案接口暂存更丰富的生成
    操作，而文献入库流程始终保留确定、可审计的降级路径。
    """

    VERSION = "paper-wiki-compiler-5"

    def __init__(self, *, wiki_store: PaperWikiStore, library_store: Any):
        self.wiki_store = wiki_store
        self.library_store = library_store

    def _fact_claim(self, fact: dict[str, Any]) -> dict[str, Any] | None:
        """把单条事实转换为 Claim，并拒绝列语义未经确认的表格指标。"""

        fact_type = str(fact.get("fact_type") or "").strip()
        scope = dict(fact.get("attributes") or {})
        if (
            fact_type in {"table_measurement", "kinetic_metric", "assay_result"}
            and str(scope.get("table_id") or "").strip()
            and str(scope.get("table_alignment_status") or "").strip().lower()
            != "aligned"
        ):
            return None
        label = strip_pdf_control_codes(
            fact.get("label") or fact_type or ""
        ).strip()
        value = strip_pdf_control_codes(fact.get("value") or "").strip()
        statement = f"{label}: {value}" if value and value not in label else (value or label)
        if not statement:
            return None
        evidence_id = str(fact.get("evidence_id") or "").strip()
        scope["fact_type"] = fact_type
        scope["fact_label"] = label
        scope["anchor_ids"] = list(fact.get("anchor_ids") or [])
        source_fact_id = str(fact.get("fact_id") or "").strip()
        if source_fact_id:
            scope["source_fact_id"] = source_fact_id
        return {
            "claim_id": source_fact_id,
            "statement": statement,
            "scope": scope,
            "evidence_ids": [evidence_id] if evidence_id else [],
            "evidence_links": (
                [
                    {
                        "evidence_id": evidence_id,
                        "relation": "supports",
                        "support_strength": 0.8,
                    }
                ]
                if evidence_id
                else []
            ),
            "support_status": "supported" if evidence_id else "manual_unverified",
            "confidence": 0.8 if evidence_id else 0.45,
            "origin": "paper_library",
        }

    @staticmethod
    def _is_entity_only_fact(fact: dict[str, Any]) -> bool:
        """判断事实是否只表达实体身份而没有独立结论。"""

        fact_type = str(fact.get("fact_type") or "").strip().casefold()
        label = str(fact.get("label") or "").strip().casefold()
        value = str(fact.get("value") or "").strip()
        return fact_type in {"mutation", "gene_alias"} or (
            label in {"mutation", "gene"} and is_valid_mutation(value)
        )

    @staticmethod
    def _is_table_prose_fact(fact: dict[str, Any]) -> bool:
        """拒绝由表格 Markdown 错误分句形成的伪正文事实。"""

        if str(fact.get("fact_type") or "").strip().casefold() != "mutation_context":
            return False
        attributes = dict(fact.get("attributes") or {})
        if str(attributes.get("source") or "").strip().casefold() == "table":
            return True
        return any(
            ":table:" in str(anchor_id or "").strip().casefold()
            for anchor_id in fact.get("anchor_ids") or []
        )

    @staticmethod
    def _mentions_mutation(text: str, mutation: str) -> bool:
        return bool(
            re.search(
                rf"(?<![A-Za-z0-9]){re.escape(mutation)}(?![A-Za-z0-9])",
                str(text or ""),
                re.IGNORECASE,
            )
        )

    def _fact_relates_to_mutation(self, fact: dict[str, Any], mutation: str) -> bool:
        attributes = dict(fact.get("attributes") or {})
        related = [
            str(item).strip()
            for key in ("mutation", "mutations", "related_mutations")
            for item in (
                attributes.get(key)
                if isinstance(attributes.get(key), list)
                else [attributes.get(key)]
            )
            if str(item or "").strip()
        ]
        if any(item.casefold() == mutation.casefold() for item in related):
            return True
        return self._mentions_mutation(
            " ".join([str(fact.get("label") or ""), str(fact.get("value") or "")]),
            mutation,
        )

    @staticmethod
    def _context_score(statement: str) -> int:
        lowered = str(statement or "").casefold()
        score = sum(2 for hint in RESULT_HINTS if hint in lowered)
        if re.search(r"\d+(?:\.\d+)?\s*(?:%|mg/l|mm|μm|um|fold)", lowered):
            score += 2
        if any(token in lowered for token in ("constructed", "purification", "method")):
            score -= 1
        return score

    @staticmethod
    def _sentence_units(text: str) -> list[str]:
        raw = re.sub(r"\s+", " ", strip_pdf_control_codes(text)).strip()
        if not raw:
            return []
        protected = SENTENCE_ABBREVIATION_RE.sub(
            lambda match: match.group(0).replace(".", "__TCODE_DOT__"),
            raw,
        )
        return [
            part.replace("__TCODE_DOT__", ".").strip()
            for part in SENTENCE_SPLIT_RE.split(protected)
            if part.strip()
        ]

    @staticmethod
    def _is_table_chunk(chunk: dict[str, Any]) -> bool:
        """阻止表格 Markdown（包括旧版分块）进入正文 Claim。"""

        kind = str(chunk.get("kind") or "").strip().casefold()
        if kind in {"table", "table_chunk"}:
            return True
        if str(chunk.get("table_id") or "").strip():
            return True
        chunk_id = str(chunk.get("chunk_id") or "").strip().casefold()
        return ":table:" in chunk_id

    def _mutation_context_claims(
        self,
        *,
        mutation: str,
        chunks: list[dict[str, Any]],
        canonical_key: str,
        doc_id: str,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        candidates: list[tuple[int, int, str, str, str]] = []
        seen: set[str] = set()
        order = 0
        for chunk in chunks:
            # 表格分块含 Markdown 分隔符，宽表格框还可能带入邻近正文。
            # 结构化表格事实仍走常规 Claim 路径，原始 Markdown 不得变成正文 Claim。
            if self._is_table_chunk(chunk):
                continue
            chunk_id = str(chunk.get("chunk_id") or "").strip()
            if not chunk_id:
                continue
            for sentence in self._sentence_units(str(chunk.get("text") or "")):
                if not self._mentions_mutation(sentence, mutation) or len(sentence) < 24:
                    continue
                normalized = sentence.casefold()
                if normalized in seen:
                    continue
                seen.add(normalized)
                # 只有 EvidenceStore 写入成功后才分配证据 ID；不能从 chunk_id
                # 猜测 ID，否则不存在的证据也可能让 Claim 显示为已支持。
                evidence_id = str(chunk.get("evidence_id") or "").strip()
                candidates.append(
                    (
                        self._context_score(sentence),
                        order,
                        sentence[:1200],
                        chunk_id,
                        evidence_id,
                    )
                )
                order += 1

        claims: list[dict[str, Any]] = []
        for _score, _order, statement, chunk_id, evidence_id in sorted(
            candidates,
            key=lambda item: (-item[0], item[1]),
        )[: max(1, int(limit))]:
            identity = hashlib.sha256(f"{chunk_id}:{statement}".encode("utf-8")).hexdigest()[:24]
            claims.append(
                self._claim_for_page(
                    {
                        "claim_id": f"context-{identity}",
                        "statement": statement,
                        "scope": {
                            "source": "paper_chunk",
                            "mutation": mutation,
                            "source_doc_id": doc_id,
                            "source_chunk_id": chunk_id,
                        },
                        "evidence_ids": [evidence_id] if evidence_id else [],
                        "evidence_links": (
                            [
                                {
                                    "evidence_id": evidence_id,
                                    "relation": "supports",
                                    "support_strength": 0.78,
                                }
                            ]
                            if evidence_id
                            else []
                        ),
                        "support_status": "supported" if evidence_id else "manual_unverified",
                        "confidence": 0.78 if evidence_id else 0.45,
                        "origin": "paper_library",
                    },
                    canonical_key,
                )
            )
        return claims

    def _ensure_operation_evidence(
        self,
        *,
        doc_id: str,
        operations: list[dict[str, Any]],
        anchors: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """校验暂存 Claim 的来源，并按需创建 Evidence 记录。"""

        ensure = getattr(self.library_store, "ensure_evidence_for_references", None)
        if not callable(ensure):
            # 兼容替代 LibraryStore；生产 PaperLibraryStore 始终提供受控方法。
            return {
                "enabled": False,
                "skipped": True,
                "reason": "library_store_does_not_support_on_demand_evidence",
            }

        fact_ids: list[str] = []
        chunk_ids: list[str] = []
        for operation in operations:
            page = dict(operation.get("page") or {})
            for claim in list(page.get("claims") or []):
                if not isinstance(claim, dict):
                    continue
                scope = dict(claim.get("scope") or {})
                fact_id = str(scope.get("source_fact_id") or "").strip()
                chunk_id = str(scope.get("source_chunk_id") or "").strip()
                if fact_id and fact_id not in fact_ids:
                    fact_ids.append(fact_id)
                # Keep the fact's versioned excerpt unchanged. Fetch only its
                # primary source chunk, including hits beyond the ingest cap.
                if anchors and fact_id and not chunk_id:
                    chunk_id = next((anchors[k] for k in scope.get("anchor_ids") or []
                                     if isinstance(k, str) and k in anchors), "")
                if chunk_id and chunk_id not in chunk_ids:
                    chunk_ids.append(chunk_id)

        try:
            result = ensure_references(ensure, doc_id, fact_ids=fact_ids, chunk_ids=chunk_ids)
        except Exception as exc:
            result = {
                "enabled": False,
                "skipped": False,
                "error": f"{type(exc).__name__}: {exc}",
                "fact_evidence_ids": {},
                "chunk_evidence_ids": {},
            }

        fact_evidence_ids = {
            str(key): str(value)
            for key, value in dict(result.get("fact_evidence_ids") or {}).items()
            if str(key).strip() and str(value).strip()
        }
        chunk_evidence_ids = {
            str(key): str(value)
            for key, value in dict(result.get("chunk_evidence_ids") or {}).items()
            if str(key).strip() and str(value).strip()
        }
        for operation in operations:
            page = operation.get("page")
            if not isinstance(page, dict):
                continue
            claims = list(page.get("claims") or [])
            for claim in claims:
                if not isinstance(claim, dict):
                    continue
                scope = dict(claim.get("scope") or {})
                fact_id = str(scope.get("source_fact_id") or "").strip()
                chunk_id = str(scope.get("source_chunk_id") or "").strip()
                if not fact_id and not chunk_id:
                    continue
                scope["source_doc_id"] = doc_id
                claim["scope"] = scope
                evidence_id = (
                    fact_evidence_ids.get(fact_id)
                    if fact_id
                    else chunk_evidence_ids.get(chunk_id)
                )
                relation = str(scope.get("evidence_relation") or "supports")
                if evidence_id:
                    support_strength = 0.8 if fact_id else 0.78
                    if relation == "context_only":
                        support_strength = 0.6
                    claim["evidence_ids"] = [evidence_id]
                    claim["evidence_links"] = [
                        {
                            "evidence_id": evidence_id,
                            "relation": relation,
                            "support_strength": support_strength,
                        }
                    ]
                    claim["support_status"] = (
                        "partially_supported" if relation == "context_only" else "supported"
                    )
                    claim["confidence"] = support_strength
                else:
                    # 无法验证的来源不能留下看似已受支持的悬空证据 ID。
                    claim["evidence_ids"] = []
                    claim["evidence_links"] = []
                    claim["support_status"] = "manual_unverified"
                    claim["confidence"] = min(float(claim.get("confidence") or 0.45), 0.45)
            page["evidence_ids"] = list(
                dict.fromkeys(
                    evidence_id
                    for claim in claims
                    if isinstance(claim, dict)
                    for evidence_id in list(claim.get("evidence_ids") or [])
                    if str(evidence_id or "").strip()
                )
            )
        return result

    def _claim_for_page(self, claim: dict[str, Any], canonical_key: str) -> dict[str, Any]:
        copied = dict(claim)
        copied["scope"] = dict(claim.get("scope") or {})
        copied["evidence_ids"] = list(claim.get("evidence_ids") or [])
        copied["evidence_links"] = [dict(item) for item in claim.get("evidence_links") or []]
        identity = str(
            copied["scope"].get("source_fact_id")
            or copied.get("claim_id")
            or copied.get("statement")
            or "claim"
        )
        copied["claim_id"] = (
            "claim-"
            + hashlib.sha256(f"{canonical_key}:{identity}".encode("utf-8")).hexdigest()[:24]
        )
        return copied

    async def compile_ingested_document(self, doc_id: str, *, job_id="", **options) -> dict[str, Any]:
        coverage = {}

        async def report(fraction, message):
            if fraction < .9:
                coverage["batches"] = message
            if job_id:
                job = await asyncio.to_thread(
                    self.wiki_store.update_job, job_id, status="running",
                    progress=.15 + .81 * fraction, message=message, only_if_running=True,
                )
                if job["status"] != "running":
                    raise RuntimeError("Wiki 抽取已停止")

        subset = options.pop("subset", None)
        failed_chunks = set()
        from tcode_agent.runtime.model_calls import background_model_calls
        # create_task inherits this scope; the caller's chat keeps its own event sink.
        with background_model_calls(self.wiki_store.state_root, job_id or doc_id):
            task = asyncio.create_task(extract_entity_operations(
                self.wiki_store, self.library_store, doc_id, progress=report, subset=subset, failed_chunks=failed_chunks,
            ))
        try:
            while job_id and not (await asyncio.wait([task], timeout=2))[0]:
                job = await asyncio.to_thread(self.wiki_store.get_job, job_id)
                if job["status"] != "running":
                    raise RuntimeError("Wiki 抽取已停止")
            extracted = await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await report(1, "正在保存审核提案")
        if subset:
            pages, claims, warnings = extracted
            if claims:
                pages.insert(0, {"type":"upsert_page","page":{
                    "canonical_key":"paper:"+doc_id, "page_type":"paper", "title":subset["title"],
                    "claims":claims, "origin":"compiler", "source_doc_ids":[doc_id]}})
            if not pages:
                raise ValueError("局部补抽未生成有效候选")
            for op in pages:
                page = op["page"]
                page["evidence_ids"] = list(dict.fromkeys(e for c in page["claims"] for e in c["evidence_ids"]))
            proposal = await asyncio.to_thread(
                self.wiki_store.stage_proposal, operations=pages, trigger_kind="paper_ingest",
                trigger_doc_ids=[doc_id], created_by=options["created_by"], parent_proposal_id=subset["parent"],
                source_mode=subset.get("mode") or "subset",
                warnings=["局部补抽：仅覆盖所选来源片段，请对照原提案核对，不代表完整论文。",*warnings])
        else:
            proposal = await asyncio.to_thread(self.compile_document, doc_id, extracted=extracted, **options)
        coverage.update(entity_pages=len(extracted[0]), warnings=proposal.get("validation", {}).get("warnings", extracted[2]))
        if failed_chunks:
            coverage["incomplete_chunks"] = len(failed_chunks)
            import json
            self.wiki_store._set_meta_value("retry:"+proposal["proposal_id"], json.dumps(sorted(failed_chunks)))
        proposal["coverage"] = coverage
        return proposal

    def compile_document(
        self,
        doc_id: str,
        *,
        created_by: str = "paper_library_manager",
        max_pages: int = 12,
        auto_approve_new_pages: bool = False,
        extracted: tuple | None = None,
    ) -> dict[str, Any]:
        """为单篇论文编译受证据约束的 Paper 与 Mutation 页面提案。"""

        # _ensure_operation_evidence resolves only the references actually staged.
        # Do not block publication on embedding every unrelated fact and visual.
        record_result = self.library_store.get_record(
            doc_id, sync_evidence=not callable(getattr(self.library_store, "ensure_evidence_for_references", None)),
        )
        record = dict(record_result.get("record") or record_result)
        metadata = dict(record.get("metadata") or {})
        title = str(metadata.get("title") or doc_id).strip()
        facts = [dict(item) for item in record.get("l2_facts") or [] if isinstance(item, dict)]
        fact_claims = [
            (fact, claim)
            for fact in facts
            if not self._is_table_prose_fact(fact)
            if (claim := self._fact_claim(fact)) is not None
        ]
        base_claims = [claim for fact, claim in fact_claims if not self._is_entity_only_fact(fact)][:80]
        chunks = [dict(item) for item in record.get("l2_chunks") or [] if isinstance(item, dict)]
        paper_key = f"paper:{doc_id}"
        claims = [self._claim_for_page(claim, paper_key) for claim in base_claims]
        for claim in claims:
            claim["scope"]["source_doc_id"] = doc_id
        evidence_ids = [
            evidence_id
            for claim in claims
            for evidence_id in claim.get("evidence_ids", [])
            if evidence_id
        ]
        paper_page = {
            "page_type": "paper",
            "canonical_key": paper_key,
            "slug": _slug(title, doc_id),
            "title": title,
            "summary": "",
            "status": "canonical",
            "source_doc_ids": [doc_id],
            "evidence_ids": list(dict.fromkeys(evidence_ids)),
            "claims": claims,
            "origin": "compiler",
            "_refresh_generated_content": True,
            "_replace_compiler_claims_for_source_doc_ids": [doc_id],
        }
        operations: list[dict[str, Any]] = [{"type": "upsert_page", "page": paper_page}]

        mutations: list[str] = []
        for fact in facts:
            for match in find_valid_mutations(
                " ".join([str(fact.get("label") or ""), str(fact.get("value") or "")])
            ):
                if match not in mutations:
                    mutations.append(match)
        for mutation in mutations[:24]:
            matching_fact_claims = [
                (fact, claim)
                for fact, claim in fact_claims
                if not self._is_entity_only_fact(fact)
                and self._fact_relates_to_mutation(fact, mutation)
            ]
            mutation_key = self.wiki_store.document_entity_key(
                "mutation", mutation, doc_id, legacy_keys=[f"mutation:{mutation.casefold()}"],
            )
            mutation_claims = self._mutation_context_claims(
                mutation=mutation,
                chunks=chunks,
                canonical_key=mutation_key,
                doc_id=doc_id,
            )
            seen_statements = {
                str(claim.get("statement") or "").strip().casefold() for claim in mutation_claims
            }
            fallback_fact_claims = (
                [
                    (fact, claim)
                    for fact, claim in matching_fact_claims
                    if str(fact.get("fact_type") or "")
                    in {"assay_result", "kinetic_metric", "table_measurement", "table_row"}
                ]
                if mutation_claims
                else matching_fact_claims
            )
            for _fact, claim in fallback_fact_claims:
                statement = str(claim.get("statement") or "").strip()
                if not statement or statement.casefold() in seen_statements:
                    continue
                mutation_claims.append(self._claim_for_page(claim, mutation_key))
                seen_statements.add(statement.casefold())
                if len(mutation_claims) >= 12:
                    break
            if not mutation_claims:
                identity_fact = next(
                    (fact for fact in facts if self._fact_relates_to_mutation(fact, mutation)),
                    {},
                )
                evidence_id = str(identity_fact.get("evidence_id") or "").strip()
                source_fact_id = str(identity_fact.get("fact_id") or "").strip()
                mutation_claims = [
                    self._claim_for_page(
                        {
                            "claim_id": f"mention-{hashlib.sha256(f'{doc_id}:{mutation}'.encode('utf-8')).hexdigest()[:24]}",
                            "statement": (
                                f"论文提及变异 {mutation}，但当前解析未提取到可独立归因的性能结果。"
                            ),
                            "scope": {
                                "mutation": mutation,
                                "source_doc_id": doc_id,
                                **(
                                    {
                                        "source_fact_id": source_fact_id,
                                        "evidence_relation": "context_only",
                                    }
                                    if source_fact_id
                                    else {}
                                ),
                            },
                            "evidence_ids": [evidence_id] if evidence_id else [],
                            "evidence_links": (
                                [{"evidence_id": evidence_id, "relation": "context_only", "support_strength": 0.6}]
                                if evidence_id
                                else []
                            ),
                            "support_status": "partially_supported" if evidence_id else "manual_unverified",
                            "confidence": 0.6 if evidence_id else 0.45,
                            "origin": "compiler",
                        },
                        mutation_key,
                    )
                ]
            operations.append(
                {
                    "type": "upsert_page",
                    "page": {
                        "page_type": "mutation",
                        "canonical_key": mutation_key,
                        "slug": mutation.casefold(),
                        "title": mutation,
                        "summary": f"该文献记载的变体：{mutation}。",
                        "status": "canonical",
                        "source_doc_ids": [doc_id],
                        "_replace_compiler_claims_for_source_doc_ids": [doc_id],
                        "_refresh_generated_content": True,
                        "evidence_ids": list(
                            dict.fromkeys(
                                evidence_id
                                for claim in mutation_claims
                                for evidence_id in claim.get("evidence_ids", [])
                            )
                        ),
                        "claims": mutation_claims,
                        "origin": "compiler",
                    },
                }
            )
        staged_operations = operations[: max(1, int(max_pages))]
        evidence_ensure = self._ensure_operation_evidence(
            doc_id=doc_id,
            operations=staged_operations,
            anchors={str(a["anchor_id"]): str(a.get("chunk_id") or "")
                     for a in record.get("evidence_anchors") or [] if isinstance(a, dict) and a.get("anchor_id")},
        )
        skipped = len(operations) - len(staged_operations)
        warnings = add_entity_findings(staged_operations, extracted) if extracted is not None else []
        for key, label in (("inactive_evidence_ids", "已停用"), ("mismatched_evidence_ids", "与论文不匹配")):
            if evidence_ensure.get(key):
                warnings.append(f"{len(evidence_ensure[key])} 条证据{label}，未作为有效依据。")
        if evidence_ensure.get("missing_count") or evidence_ensure.get("error") or evidence_ensure.get("capped"):
            warnings.append("部分来源未完成同步，请在证据库中检查原论文。")
        if skipped:
            warnings.append(f"基础页面预算不足，另有 {skipped} 项未进入首轮暂存。")
        if metadata.get("table_count") == 0 and any(
            re.search(r"\btable\s+\d+\b", str(chunk.get("text") or ""), re.IGNORECASE) for chunk in chunks
        ):
            warnings.append("正文提到表格，但未提取到结构化表格。请对照原文核对行列、数值与反应类型后再批准测量。")
        proposal = self.wiki_store.stage_proposal(
            operations=staged_operations,
            trigger_kind="paper_ingest",
            trigger_doc_ids=[doc_id],
            created_by=created_by,
            compiler_version=self.VERSION,
            require_evidence=True,
            warnings=warnings,
        )
        proposal["evidence_ensure"] = evidence_ensure
        if (auto_approve_new_pages and not warnings and not any(extracted or ())
                and not proposal["validation"].get("source_review", {}).get("batches")
                and not proposal["validation"].get("warnings") and self._creates_only_new_pages(proposal)):
            applied = self.wiki_store.approve_and_apply_proposal(
                str(proposal["proposal_id"]),
                actor=created_by,
                expected_hash=str(proposal["proposal_hash"]),
                comment="文献上传后自动批准首次创建的 Wiki 页面",
                require_new_pages_only=True,
            )
            applied["evidence_ensure"] = evidence_ensure
            return applied
        return proposal

    @staticmethod
    def _creates_only_new_pages(proposal: dict[str, Any]) -> bool:
        operations = list(proposal.get("operations") or [])
        return bool(
            str(proposal.get("status") or "") == "pending_review"
            and str(proposal.get("trigger_kind") or "") == "paper_ingest"
            and operations
            and all(
                str(operation.get("type") or "") == "upsert_page"
                and not str((operation.get("page") or {}).get("page_id") or "").strip()
                and not operation.get("before")
                for operation in operations
            )
        )
