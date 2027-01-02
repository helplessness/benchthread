"""Turn-local evidence ledger derived from tool results and artifacts."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any

from .source_receipts import DELEGATED_SOURCE_TOOLS, checked_citations, observed_source_records


_EVIDENCE_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+|[\u4e00-\u9fff]{2,}")


def _evidence_tokens(value: Any) -> set[str]:
    return {
        token.lower()
        for token in _EVIDENCE_TOKEN_RE.findall(str(value or ""))
        if len(token.strip()) >= 2
    }


def _delegation_evidence(metadata: dict) -> dict:
    """Keep the current delegation's outcomes and reads visible past the parent preview."""
    from ..subtask_handoff import tool_execution_skipped
    from ..swarm.outcomes import member_reports
    from .telemetry import redact_telemetry_value

    if tool_execution_skipped("completed", metadata) or metadata.get("semantic_disposition") == "superseded_neutral":
        return {}
    facts = {key: metadata[key] for key in (
        "scheduler_mode", "effective_scheduler_mode", "engine", "topology", "status", "participant_count",
        "successful_count", "failed_count", "communication_rounds_run", "peer_review_run",
    ) if isinstance(metadata.get(key), (str, int))}
    for key in ("subagents", "skipped_subagents", "failed_subagents", "partial_subagents", "cancelled_subagents"):
        names = metadata.get(key)
        if isinstance(names, list) and names:
            facts[key] = [name for name in names[:12] if isinstance(name, str)]
    facts = redact_telemetry_value(facts, text_limit=96)
    auto = metadata.get("engine") in ("swarms_auto_swarm_builder", "opencode_go", "codex_chatgpt", "local_model")
    tasks = metadata.get("member_reports" if auto else "tasks")
    if metadata.get("scheduler_mode") in {"chain", "swarm", "auto_swarm_builder"} and isinstance(tasks, list):
        reports = member_reports(
            (item.get("agent"), item.get("excerpt" if auto else "content")) for item in tasks
            if isinstance(item, dict) and (auto or item.get("status") == "completed") and item.get("attempted", True)
            and not item.get("error") and not tool_execution_skipped("completed", item)
        )
        if reports:
            facts["member_reports"] = reports

    # Retain the first receipt per member, then prefer distinct source files
    # over duplicate reads. Fill any remaining space with other observations.
    first_reads, distinct, extra = {}, {}, []
    for row in delegated_reads(metadata):
        if row["agent"] not in first_reads:
            first_reads[row["agent"]] = row
        elif row["path"] not in distinct and len(distinct) < 8:
            distinct[row["path"]] = row
        elif len(extra) < 8:
            extra.append(row)
        if len(first_reads) == 8:
            break
    if first_reads:
        seen = {r["path"] for r in first_reads.values()}
        reads = [*first_reads.values(), *(v for k, v in distinct.items() if k not in seen),
                 *(v for k, v in distinct.items() if k in seen), *extra]
        facts["observed_reads"] = redact_telemetry_value(reads[:8], text_limit=700)
    return facts


def delegated_reads(metadata: dict):
    """Iterate over successful reads performed in this specific invocation."""
    from ..subtask_handoff import tool_execution_skipped

    if tool_execution_skipped("completed", metadata) or metadata.get("semantic_disposition") == "superseded_neutral":
        return
    # Use only receipts in this tool result. The child session may already
    # contain older reads, and reopening a file would observe a different time.
    trace = metadata.get("tool_trace")
    for row in trace if isinstance(trace, list) else ():
        if (not isinstance(row, dict) or row.get("tool_name") != "read" or row.get("state") != "completed"
                or row.get("error_preview") or row.get("error")):
            continue
        meta = row.get("metadata") or {}
        if (not isinstance(meta, dict) or tool_execution_skipped("completed", meta)
                or meta.get("semantic_disposition") == "superseded_neutral"):
            continue
        args = row.get("arguments")
        preview = row.get("output_preview")
        if not isinstance(args, dict) or not isinstance(preview, str) or not preview.strip():
            continue
        path = args.get("filePath") or args.get("file_path")
        if not isinstance(path, str) or not path.strip():
            continue
        yield {"agent": str(row.get("agent") or metadata.get("subagent") or ""),
               "call_id": str(row.get("call_id") or ""), "path": path, "excerpt": preview}


def _call_facts(tool_name: str, arguments: dict, metadata: dict) -> dict[str, Any]:
    """Bounded, safe call facts; do not copy arbitrary tool arguments."""
    from .telemetry import redact_telemetry_text

    parameters: dict[str, Any] = {}
    description = arguments.get("description")
    if isinstance(description, str) and description.strip():
        parameters["description"] = redact_telemetry_text(description, limit=240)
    timeout = arguments.get("timeout")
    if type(timeout) is int and timeout > 0:
        parameters["requested_timeout_seconds"] = timeout
    if type(arguments.get("wait")) is bool:
        parameters["wait"] = arguments["wait"]

    facts = {"call_parameters": parameters} if parameters else {}
    if tool_name == "browser" and metadata.get("desktop_browser") is True:
        url = str(metadata.get("url") or "").partition("#")[0]
        session = str(metadata.get("browser_session_id") or "")
        if url.startswith(("https://", "http://")) and session:
            facts["browser_page_key"] = hashlib.sha256((session + "\n" + url).encode()).hexdigest()
            facts["browser_error"] = metadata.get("error_code")
            facts["browser_action"] = arguments.get("action")
    if tool_name in {"bash", "exec"}:
        execution = {}
        if metadata.get("sandbox") is True and isinstance(metadata.get("published_checkout"), dict):
            facts["published_checkout"] = metadata["published_checkout"]
        for key in ("execution_timeout_seconds", "wait_timeout_seconds"):
            value = metadata.get(key)
            if type(value) is int and value > 0:
                execution[key] = value
        exit_code = metadata.get("exitCode", metadata.get("returncode"))
        if type(exit_code) is int:
            execution["exit_code"] = exit_code
        status = metadata.get("sandbox_status") or metadata.get("status")
        if status in ("completed", "failed", "running", "timed_out", "conflict", "terminated", "missing"):
            execution["process_status"] = status
        if metadata.get("backend") in {"macos-seatbelt", "desktop-linux"} and metadata.get("sandbox") is True:
            execution["isolation"] = metadata["backend"]
            if metadata.get("network") == "disabled":
                execution["network"] = "disabled"
            if isinstance(metadata.get("artifacts"), list):
                execution["exported_artifact_count"] = len(metadata["artifacts"])
        if execution:
            facts["execution"] = execution
    if tool_name in {"bash", "exec", "skill_run", "write", "edit"} and metadata.get("sandbox") is True:
        job = str(metadata.get("sandbox_job_id") or "")
        if (
            metadata.get("backend") in {"macos-seatbelt", "desktop-linux"}
            and re.fullmatch(r"native-[0-9a-f]{32}", job)
            and isinstance(metadata.get("published_outputs"), list)
        ):
            prefix = f"artifacts/local/{job}/"
            file_write = tool_name in {"write", "edit"}
            managed_path = metadata.get("relative_path")
            outputs = []
            for item in metadata["published_outputs"][:256]:
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path") or "").removeprefix("/workspace/")
                digest, size = item.get("sha256"), item.get("size")
                if (
                    (path == managed_path if file_write else path.startswith(prefix))
                    and len(path) <= 4096
                    and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)
                    and type(size) is int and size >= 0
                ):
                    outputs.append({"path": path, "sha256": digest, "size": size})
            if outputs:
                facts["published_outputs"] = outputs
    if tool_name == "artifact_import" and isinstance(metadata.get("published_outputs"), list):
        # The built-in importer emits its receipt only after an authorized write.
        facts["published_outputs"] = metadata["published_outputs"][:1]
    return facts


def _workspace_read(call: Any, metadata: dict) -> str:
    """A workspace read is identified by the host resolution, never model arguments or output."""
    from .telemetry import redact_telemetry_text

    name = metadata.get("relative_path")
    if (not isinstance(name, str) or not name or len(name) > 1024 or not name.isprintable()
            or metadata.get("workspace_io_guarded") is not True or metadata.get("external_mount")
            or metadata.get("workspace_io_blocked") or metadata.get("synthetic") or metadata.get("permission_denied")
            or getattr(call, "compacted_at", None) or metadata.get("container_path") != "/workspace/" + name
            or redact_telemetry_text(name) != name):
        return ""
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or str(path) != name:
        return ""
    return name


@dataclass
class EvidenceEntry:
    tool_name: str
    call_id: str = ""
    status: str = "completed"
    content_preview: str = ""
    content_hash: str = ""
    output_path: str = ""
    truncated: bool = False
    references: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EvidenceLedger:
    entries: list[EvidenceEntry] = field(default_factory=list)
    # Requirements, not observations or evidence of completion.
    applied_user_guidance: tuple[str, ...] = ()
    goal_claim_bindings: list[dict[str, str]] = field(default_factory=list)
    ordinary_source_review: bool = False
    # An optional in-process observer. Never evidence, never serialised.
    learning_review: Any = field(default=None, repr=False, compare=False)
    # A quoted input for semantic recall only. Never counts as execution.
    prior_side_notes: tuple[str, ...] = field(default=(), repr=False)
    continuation: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_messages(
        cls,
        messages: list[Any],
        *,
        preview_chars: int = 1200,
        turn_id: str = "",
        include_web_evidence: bool = False,
        ordinary_source_review: bool = False,
    ) -> "EvidenceLedger":
        entries: list[EvidenceEntry] = []
        for message in messages or []:
            if str(getattr(message, "role", "") or "") != "tool":
                continue
            content = str(getattr(message, "content", "") or "")
            digest = hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()
            for tool_call in list(getattr(message, "tool_calls", []) or []):
                tool_name = str(getattr(tool_call, "tool_name", "") or "")
                limit = max(preview_chars, 16_000) if tool_name in {"intelligent_page", "canvas", "knowledge_search"} else preview_chars
                metadata = dict(getattr(tool_call, "metadata", {}) or {})
                if metadata.get("hypothesis_map") or metadata.get("research_changes"):
                    limit = max(preview_chars, 16_000)
                state = getattr(tool_call, "state", None)
                state_value = str(getattr(state, "value", state) or "").strip().lower()
                error = str(getattr(tool_call, "error", "") or "").strip()
                refs = {
                    key: metadata.get(key)
                    for key in (
                        "task_id",
                        "session_id",
                        "doc_id",
                        "record_path",
                        "downloaded_pdf_paths",
                        "artifacts",
                        "tool_execution_log_paths",
                        "research_grounding",
                        "hypothesis_map",
                        "research_changes",
                        "sources",
                        "approval_id",
                        "approval_status",
                        "provider_receipt",
                        "guidance_ids",
                        "semantic_disposition",
                        "superseded_by_guidance",
                        "argument_validation",
                        "execution_skipped",
                    )
                    if metadata.get(key) not in (None, "", [], {})
                }
                # Bind composition recovery to the same intended scene, not an
                # unrelated successful read/style or another drawing.
                arguments = getattr(tool_call, "arguments", {}) or {}
                if ordinary_source_review and state_value == "completed" and not error and not metadata.get("execution_skipped"):
                    if tool_name in DELEGATED_SOURCE_TOOLS and not getattr(tool_call, "compacted_at", None):
                        if delegation := _delegation_evidence(metadata):
                            refs["delegation"] = delegation
                    if sources := observed_source_records(tool_call):
                        refs["source_records"] = sources
                    if tool_name == "webfetch" and arguments.get("view") == "sections":
                        refs["source_view"] = "section_index_only"
                if (include_web_evidence and tool_name == "webfetch" and isinstance(arguments, dict)
                        and arguments.get("view") == "evidence" and not error and state_value == "completed"):
                    # Keep bounded section excerpts together: a single section can
                    # contain adjacent experiments with different substrates.
                    limit = max(limit, 8500)
                    refs["web_evidence_section"] = True
                public_browser = metadata.get("public_browser_evidence") if tool_name == "task" else None
                if (include_web_evidence and state_value == "completed" and not error
                        and isinstance(public_browser, dict) and str(public_browser.get("text") or "").strip()):
                    refs["browser_page_read"] = True
                    refs["browser_public_url"] = public_browser.get("url")
                    refs["browser_public_title"] = str(public_browser.get("title") or "")[:240]
                    content = str(public_browser["text"])[:4000]
                    limit = max(limit, 4200)
                refs["call_order"] = len(entries) + 1
                if (state_value == "completed" and not error and metadata.get("tracker") == "sqlite"
                        and metadata.get("accepted_async") is True and metadata.get("identifier_kind") == "local_acceptance_id"
                        and metadata.get("status") in {"queued", "deduped"}
                        and tool_name in {"mcp_job-protocol-mcp_submit_job", f"mcp_{metadata.get('routed_server')}_{metadata.get('routed_tool')}"}
                        and re.fullmatch(r"LOCAL-[\w-]{1,100}", str(metadata.get("identifier") or ""))):
                    refs["local_queue_receipt"] = {"identifier": metadata["identifier"], "status": metadata["status"]}
                if (
                    state_value in {"completed", "error", "interrupted"}
                    and not metadata.get("execution_skipped")
                    and isinstance(arguments, dict)
                ):
                    refs.update(_call_facts(tool_name, arguments, metadata))
                    if state_value == "completed" and not error and tool_name == "read" and getattr(tool_call, "call_id", ""):
                        if path := _workspace_read(tool_call, metadata):
                            refs["workspace_read"] = path
                            refs["complete_read"] = (
                                all(metadata.get(k) is False for k in ("hasMore", "prefixOmitted", "truncated"))
                                and not getattr(tool_call, "truncated", False) and arguments.get("offset", 1) == 1
                                and not arguments.get("columnOffset") and "[truncated]" not in content.lower()
                            )
                    if tool_name in {"exec", "bash"} and not metadata.get("synthetic"):
                        start, end = getattr(tool_call, "start_time", None), getattr(tool_call, "end_time", None)
                        if type(start) is int and type(end) is int and 0 < start <= end:
                            refs["tool_elapsed_ms"] = end - start
                execution = refs.get("execution") or {}
                if refs.get("browser_page_key") and state_value == "completed" and not error:
                    try:
                        page = json.loads(content)
                        if isinstance(page, dict) and isinstance(page.get("text"), str) and page["text"].strip():
                            refs["browser_page_read"] = True
                            # Include actual page text, not just element headings, for semantic review.
                            limit = max(limit, 8500)
                    except ValueError:
                        pass
                process_failed = (
                    execution.get("exit_code") not in (None, 0)
                    or execution.get("process_status") in {"failed", "timed_out", "conflict", "terminated", "missing"}
                )
                if tool_name == "canvas" and arguments.get("action") == "compose":
                    try:
                        scene = json.loads(arguments.get("scene_json", ""))
                        identity = [scene.get("id"), scene.get("title")]
                        if all(isinstance(value, str) and value.strip() for value in identity):
                            refs["operation_key"] = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
                    except (ValueError, TypeError, AttributeError):
                        pass
                entries.append(
                    EvidenceEntry(
                        tool_name=tool_name,
                        call_id=str(getattr(tool_call, "call_id", "") or ""),
                        status=(
                            "superseded"
                            if metadata.get("semantic_disposition")
                            == "superseded_neutral"
                            else "error"
                            if error or process_failed
                            else (state_value or "completed")
                        ),
                        content_preview=content[:limit],
                        content_hash=digest,
                        output_path=str(
                            metadata.get("output_path")
                            or getattr(tool_call, "output_path", "")
                            or ""
                        ),
                        truncated=bool(
                            metadata.get("truncated")
                            or getattr(tool_call, "truncated", False)
                            or "[truncated]" in content.lower()
                            or len(content) > limit
                        ),
                        references=refs,
                    )
                )
        from ..message_context import applied_turn_guidance

        return cls(entries=entries, applied_user_guidance=applied_turn_guidance(messages, turn_id))

    def has_tool_evidence(self) -> bool:
        return bool(self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {"entries": [entry.to_dict() for entry in self.entries]}

    def compact(self, *, max_entries: int = 20) -> dict[str, Any]:
        selected = self.entries[-max(1, max_entries) :]
        return {
            "entry_count": len(self.entries),
            "failed_count": sum(1 for entry in self.entries if entry.status == "error"),
            "truncated_count": sum(1 for entry in self.entries if entry.truncated),
            "entries": [entry.to_dict() for entry in selected],
        }

    def slice_for_contract(
        self,
        contract: Any,
        candidate: str = "",
        *,
        max_entries: int = 20,
        preview_chars: int = 1200,
    ) -> dict[str, Any]:
        """Select evidence relevant to the acceptance contract.

        The semantic validator must not receive a whole conversation or an
        arbitrary tail of tool output.  Ranking is deterministic and keeps
        source hashes/references so a decision can be audited.
        """

        contract_payload = (
            contract.to_dict()
            if hasattr(contract, "to_dict")
            else dict(contract or {})
            if isinstance(contract, dict)
            else {}
        )
        query_text = json.dumps(contract_payload, ensure_ascii=False, default=str)
        query_tokens = _evidence_tokens(query_text)
        candidate_tokens = _evidence_tokens(str(candidate or "")[:12_000])
        expected_paths: set[str] = set()
        for criterion in getattr(contract, "success_criteria", []) or []:
            for artifact in getattr(criterion, "expected_artifacts", []) or []:
                if isinstance(artifact, dict) and str(artifact.get("path") or "").strip():
                    expected_paths.add(str(artifact.get("path") or "").strip())

        bound_ids = {row['call_id'] for row in self.goal_claim_bindings}
        cited_sources = {url for url, _, _ in checked_citations(candidate, [])} if self.ordinary_source_review else set()
        ranked: list[tuple[float, int, EvidenceEntry]] = []
        for index, entry in enumerate(self.entries):
            serialized_refs = json.dumps(
                entry.references or {}, ensure_ascii=False, sort_keys=True, default=str
            )
            haystack = " ".join(
                (
                    entry.tool_name,
                    entry.call_id,
                    entry.content_preview,
                    entry.output_path,
                    serialized_refs,
                )
            )
            tokens = _evidence_tokens(haystack)
            contract_overlap = len(tokens & query_tokens) / max(1, len(query_tokens))
            candidate_overlap = len(tokens & candidate_tokens) / max(
                1, len(candidate_tokens)
            )
            path_match = 1.0 if entry.output_path in expected_paths else 0.0
            failure_weight = 0.15 if entry.status in {"error", "failed"} else 0.0
            score = contract_overlap * 0.55 + candidate_overlap * 0.2 + path_match + failure_weight
            if entry.references.get("local_queue_receipt") or entry.references.get("async_result"):
                score += 1
            if (entry.references.get("web_evidence_section") or entry.references.get("browser_page_read")) and candidate_overlap:
                score += 0.25
            if entry.call_id in bound_ids:
                score += 10
            if entry.references.get("requested_read"):
                score += 1
            if (path := entry.references.get("workspace_read")) and path in query_text:
                score += 1
            if self.applied_user_guidance and entry.references.get("tool_elapsed_ms"):
                score += 0.25
            if cited_sources.intersection(row["url"] for row in entry.references.get("source_records", [])):
                score += 1
            if score > 0 or not query_tokens:
                ranked.append((score, index, entry))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        safe_limit = max(1, int(max_entries or 20))
        selected = ranked[:safe_limit]
        if not selected and self.entries:
            selected = [
                (0.0, index, entry)
                for index, entry in enumerate(self.entries[-safe_limit:])
            ]

        entries: list[dict[str, Any]] = []
        extended_sections = 0
        for score, _, entry in selected:
            payload = entry.to_dict()
            # Local diagnostic logs are not evidence available to the verifier.
            payload["references"].pop("tool_execution_log_paths", None)
            preview = str(payload.get("content_preview") or "")
            limit = max(preview_chars, 16_000) if entry.tool_name in {"intelligent_page", "canvas", "knowledge_search"} or entry.references.get("hypothesis_map") or entry.references.get("research_changes") else preview_chars
            if entry.references.get("requested_read") or entry.references.get("async_result"):
                # Named inputs and JSON receipts are already bounded by the host.
                # Clipping again can silently remove the last measurements.
                limit = max(limit, len(preview))
            if (entry.references.get("web_evidence_section") or entry.references.get("browser_page_read")) and extended_sections < 6:
                limit = max(limit, 8500)
                extended_sections += 1
            if len(preview) > limit:
                payload["content_preview"] = (
                    preview[: max(0, limit - 24)] + " ...[truncated]"
                )
                payload["truncated"] = True
            payload["relevance_score"] = round(score, 5)
            entries.append(payload)
        return {
            "schema": "tcode.verifier-evidence-slice/v1",
            "entry_count": len(self.entries),
            "selected_count": len(entries),
            "failed_count": sum(1 for entry in self.entries if entry.status == "error"),
            "truncated_count": sum(1 for entry in self.entries if entry.truncated),
            "entries": entries,
            **({"goal_claim_bindings": self.goal_claim_bindings} if self.goal_claim_bindings else {}),
        }
