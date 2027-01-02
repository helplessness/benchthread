"""Candidate registry and promotion ledger for protein run workspaces."""

import hashlib
import json
import os
import re
import io
from itertools import islice
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from tcode_agent.workspace.run_files import read_run_file, replace_run_file, run_file_digest, write_run_json


_FASTA_SUFFIXES = {".fa", ".faa", ".fasta", ".fas", ".fsa"}
_PROMOTION_AGENTS = {
    "protein_orchestrator",
    "protein_verifier",
    "protein_report",
    "worker_verifier",
    "worker_report",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_json(root, path):
    with read_run_file(root, path) as stream:
        return json.load(stream)


def _safe_id(value: str, *, fallback: str = "candidate") -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-.")
    return (normalized[:80] or fallback).lower()


def candidate_index_path(run_root: str | Path) -> Path:
    return Path(run_root).expanduser().resolve(strict=False) / "candidates.json"


def _empty_index(run_root: Path) -> dict[str, Any]:
    return {
        "schema": "tcode.protein-candidates.v1",
        "run_root": run_root.as_posix(),
        "updated_at": _utc_now(),
        "candidates": [],
        "decisions": [],
    }


def load_candidate_index(run_root: str | Path) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    path = candidate_index_path(root)
    try:
        payload = _read_json(root, path)
    except FileNotFoundError:
        return _empty_index(root)
    if not isinstance(payload, dict) or any(not isinstance(payload.get(k, []), list) for k in ("decisions", "candidates")):
        raise ValueError("invalid candidate registry")
    payload["schema"] = "tcode.protein-candidates.v1"
    payload["run_root"] = root.as_posix()
    payload["candidates"] = [
        dict(item)
        for item in list(payload.get("candidates") or [])
        if isinstance(item, dict) and str(item.get("candidate_id") or "").strip()
    ]
    payload["decisions"] = [
        dict(item)
        for item in list(payload.get("decisions") or [])
        if isinstance(item, dict)
    ]
    return payload


def save_candidate_index(run_root: str | Path, index: dict[str, Any]) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    payload = dict(index or {})
    payload["schema"] = "tcode.protein-candidates.v1"
    payload["run_root"] = root.as_posix()
    payload["updated_at"] = _utc_now()
    payload["candidates"] = sorted(
        [dict(item) for item in list(payload.get("candidates") or []) if isinstance(item, dict)],
        key=lambda item: str(item.get("candidate_id") or ""),
    )
    payload["decisions"] = list(payload.get("decisions") or [])[-200:]
    write_run_json(root, candidate_index_path(root), payload)
    _update_manifest(root, payload)
    return payload


def _update_manifest(run_root: Path, index: dict[str, Any]) -> None:
    manifest_path = run_root / "manifest.json"
    if not manifest_path.is_file():
        return
    try:
        manifest = _read_json(run_root, manifest_path)
    except (OSError, TypeError, ValueError):
        return
    if not isinstance(manifest, dict):
        return
    manifest["candidate_registry"] = candidate_manifest_summary(run_root, index)
    write_run_json(run_root, manifest_path, manifest)


def candidate_manifest_summary(
    run_root: str | Path,
    index: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    payload = dict(index or load_candidate_index(root))
    candidates = list(payload.get("candidates") or [])
    decisions = list(payload.get("decisions") or [])
    return {
        "path": candidate_index_path(root).as_posix(),
        "candidate_count": len(candidates),
        "promoted_count": sum(
            1 for item in candidates if str(item.get("stage") or "") == "promoted"
        ),
        "candidates": candidates[:200],
        "candidates_truncated": len(candidates) > 200,
        "decisions": decisions[-200:],
    }


def _parse_fasta(root: Path, path: Path) -> Iterable[tuple[str, str]]:
    header = ""
    sequence_parts: list[str] = []
    with read_run_file(root, path) as stream, io.TextIOWrapper(stream, errors="replace", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith(";"):
                continue
            if line.startswith(">"):
                if header and sequence_parts:
                    yield header, "".join(sequence_parts)
                header = line[1:].strip() or path.stem
                sequence_parts = []
            elif header:
                sequence_parts.append(re.sub(r"\s+", "", line).upper())
    if header and sequence_parts:
        yield header, "".join(sequence_parts)


def _fasta_sources(
    run_root: Path,
    input_resources: list[dict[str, Any]],
) -> Iterable[tuple[Path, str, str, str]]:
    seen: set[str] = set()
    for item in input_resources:
        # A serialized manifest is not a grant to open a host path. Only
        # inspect snapshots owned by this run, never the original mount.
        rel = Path(str(item.get("relative_path") or ""))
        if not rel.parts or rel.parts[0] != "inputs" or ".." in rel.parts or item.get("mounted"):
            continue
        source = run_root / rel
        if source.resolve() != source:
            continue
        candidates = [source] if source.is_file() else islice(source.rglob("*"), 512)
        for path in candidates:
            if not path.is_file() or path.suffix.lower() not in _FASTA_SUFFIXES:
                continue
            key = path.resolve(strict=False).as_posix()
            if key in seen:
                continue
            seen.add(key)
            yield (
                path,
                str(item.get("relative_path") or f"inputs/{path.name}"),
                str(item.get("container_path") or f"/workspace/inputs/{path.name}"),
                "input",
            )
    outputs_dir = run_root / "outputs"
    if outputs_dir.is_dir() and not outputs_dir.is_symlink():
        for path in outputs_dir.rglob("*"):
            if (
                not path.is_file()
                or path.suffix.lower() not in _FASTA_SUFFIXES
                or path.is_relative_to(outputs_dir / "promoted")
            ):
                continue
            key = path.resolve(strict=False).as_posix()
            if key in seen:
                continue
            seen.add(key)
            relative = path.relative_to(run_root).as_posix()
            yield path, relative, f"/workspace/{relative}", "generated"


def sync_candidate_index(
    run_root: str | Path,
    *,
    input_resources: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    if input_resources is None:
        input_resources = _manifest_inputs(root)
    index = load_candidate_index(root)
    existing = {
        str(item.get("candidate_id") or ""): dict(item)
        for item in list(index.get("candidates") or [])
        if isinstance(item, dict)
    }
    try:
        max_candidates = max(
            1,
            int(os.environ.get("TCODE_PROTEIN_RUN_MAX_CANDIDATES", "5000") or "5000"),
        )
    except (TypeError, ValueError):
        max_candidates = 5000
    discovered = 0
    for path, relative, container, origin in _fasta_sources(
        root,
        list(input_resources or []),
    ):
        try:
            artifact_sha = run_file_digest(root, path)
            for header, sequence in _parse_fasta(root, path):
                if discovered >= max_candidates:
                    break
                sequence_sha = hashlib.sha256(sequence.encode("utf-8")).hexdigest()
                candidate_id = f"{_safe_id(header.split()[0])}-{sequence_sha[:10]}"
                current = existing.get(candidate_id, {})
                artifacts = [
                    dict(item)
                    for item in list(current.get("artifacts") or [])
                    if isinstance(item, dict)
                ]
                artifact = {
                    "path": path.as_posix(),
                    "relative_path": relative,
                    "container_path": container,
                    "sha256": artifact_sha,
                    "origin": origin,
                }
                if not any(item.get("path") == artifact["path"] for item in artifacts):
                    artifacts.append(artifact)
                existing[candidate_id] = {
                    **current,
                    "candidate_id": candidate_id,
                    "name": str(current.get("name") or header),
                    "sequence_sha256": sequence_sha,
                    "sequence_length": len(sequence),
                    "stage": str(current.get("stage") or "discovered"),
                    "metrics": dict(current.get("metrics") or {}),
                    "evidence": list(current.get("evidence") or []),
                    "artifacts": artifacts,
                    "discovered_at": str(current.get("discovered_at") or _utc_now()),
                    "updated_at": _utc_now(),
                }
                discovered += 1
        except (OSError, UnicodeError, ValueError):
            continue
    index["candidates"] = list(existing.values())
    return save_candidate_index(root, index)


def _resolve_run_artifact(run_root: Path, raw_path: str) -> Path:
    raw = str(raw_path or "").strip()
    if not raw:
        raise ValueError("candidate artifact path is required")
    if raw == "/workspace":
        candidate = run_root
    elif raw.startswith("/workspace/"):
        candidate = run_root / raw[len("/workspace/") :]
    else:
        path = Path(raw).expanduser()
        candidate = path if path.is_absolute() else run_root / path
    if (not candidate.is_relative_to(run_root) or ".." in candidate.parts
            or candidate.relative_to(run_root).parts[:1] not in (("inputs",), ("outputs",))):
        raise ValueError("candidate artifacts must be under run inputs/ or outputs/")
    with read_run_file(run_root, candidate):
        pass
    return candidate


def register_candidate(
    run_root: str | Path,
    *,
    candidate_id: str,
    artifact_paths: list[str],
    metrics: Optional[dict[str, Any]] = None,
    evidence: Optional[list[str]] = None,
    notes: str = "",
    actor: str = "",
) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    index = sync_candidate_index(root, input_resources=_manifest_inputs(root))
    normalized_id = _safe_id(candidate_id)
    by_id = {
        str(item.get("candidate_id") or ""): dict(item)
        for item in list(index.get("candidates") or [])
        if isinstance(item, dict)
    }
    current = by_id.get(normalized_id, {})
    artifacts = [
        dict(item) for item in list(current.get("artifacts") or []) if isinstance(item, dict)
    ]
    for raw_path in artifact_paths:
        path = _resolve_run_artifact(root, raw_path)
        relative = path.relative_to(root).as_posix()
        record = {
            "path": path.as_posix(),
            "relative_path": relative,
            "container_path": f"/workspace/{relative}",
            "sha256": run_file_digest(root, path),
            "origin": "input" if relative.startswith("inputs/") else "generated",
        }
        if not any(item.get("path") == record["path"] for item in artifacts):
            artifacts.append(record)
    if not artifacts:
        raise ValueError("candidate registration requires at least one input/output artifact")
    normalized_metrics: dict[str, Any] = dict(current.get("metrics") or {})
    for key, value in dict(metrics or {}).items():
        name = str(key or "").strip()
        if name:
            normalized_metrics[name] = value
    candidate = {
        **current,
        "candidate_id": normalized_id,
        "name": str(current.get("name") or candidate_id).strip() or normalized_id,
        "stage": str(current.get("stage") or "registered"),
        "metrics": normalized_metrics,
        "evidence": list(dict.fromkeys([*list(current.get("evidence") or []), *list(evidence or [])])),
        "artifacts": artifacts,
        "notes": str(notes or current.get("notes") or "").strip(),
        "registered_by": str(actor or current.get("registered_by") or "").strip(),
        "registered_at": str(current.get("registered_at") or _utc_now()),
        "updated_at": _utc_now(),
    }
    by_id[normalized_id] = candidate
    index["candidates"] = list(by_id.values())
    save_candidate_index(root, index)
    return candidate


def compare_candidates(
    run_root: str | Path,
    *,
    metric: str = "",
    direction: str = "max",
    candidate_ids: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    root = Path(run_root).expanduser().resolve(strict=False)
    index = sync_candidate_index(root, input_resources=_manifest_inputs(root))
    selected = {
        _safe_id(item) for item in list(candidate_ids or []) if str(item or "").strip()
    }
    candidates = [
        dict(item)
        for item in list(index.get("candidates") or [])
        if isinstance(item, dict)
        and (not selected or str(item.get("candidate_id") or "") in selected)
    ]
    metric_name = str(metric or "").strip()
    if not metric_name:
        return candidates
    reverse = str(direction or "max").strip().lower() != "min"

    def _rank(item: dict[str, Any]) -> tuple[int, float]:
        value = dict(item.get("metrics") or {}).get(metric_name)
        try:
            return 1, float(value)
        except (TypeError, ValueError):
            return 0, float("-inf") if reverse else float("inf")

    return sorted(candidates, key=_rank, reverse=reverse)


def promote_candidate(
    run_root: str | Path,
    *,
    candidate_id: str,
    reason: str,
    evidence: list[str],
    review_verdict: str,
    actor: str,
) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve(strict=False)
    normalized_actor = str(actor or "").strip().lower()
    if normalized_actor not in _PROMOTION_AGENTS:
        raise PermissionError("candidate promotion requires verifier/report/orchestrator role")
    if str(review_verdict or "").strip().upper() != "PASS":
        raise ValueError("candidate promotion requires review_verdict=PASS")
    if not str(reason or "").strip() or not list(evidence or []):
        raise ValueError("candidate promotion requires a reason and evidence references")

    index = sync_candidate_index(root, input_resources=_manifest_inputs(root))
    normalized_id = _safe_id(candidate_id)
    candidates = [dict(item) for item in list(index.get("candidates") or [])]
    candidate = next(
        (item for item in candidates if item.get("candidate_id") == normalized_id),
        None,
    )
    if candidate is None:
        raise KeyError(f"protein candidate not found: {normalized_id}")
    artifacts = [dict(item) for item in list(candidate.get("artifacts") or [])]
    if not artifacts:
        raise ValueError("candidate has no auditable artifacts")

    promoted_dir = root / "outputs" / "promoted" / normalized_id
    for item in artifacts:
        source = _resolve_run_artifact(root, item.get("path"))
        if run_file_digest(root, source) != item.get("sha256"):
            raise ValueError("candidate artifact has changed since registration")
    promoted_artifacts: list[dict[str, Any]] = []
    expected_sequence_sha = str(candidate.get("sequence_sha256") or "").strip()
    selected_sequence = ""
    if expected_sequence_sha:
        for item in artifacts:
            source = _resolve_run_artifact(root, item.get("path"))
            if source.suffix.lower() not in _FASTA_SUFFIXES:
                continue
            try:
                for _header, sequence in _parse_fasta(root, source):
                    if hashlib.sha256(sequence.encode("utf-8")).hexdigest() == expected_sequence_sha:
                        selected_sequence = sequence
                        break
            except (OSError, UnicodeError):
                continue
            if selected_sequence:
                break
    if selected_sequence:
        selected_fasta = promoted_dir / "candidate.fasta"
        wrapped = "\n".join(
            selected_sequence[index : index + 80]
            for index in range(0, len(selected_sequence), 80)
        )
        with replace_run_file(root, selected_fasta) as out:
            out.write(f">{normalized_id}\n{wrapped}\n".encode("utf-8"))
        promoted_artifacts.append(
            {
                "path": selected_fasta.as_posix(),
                "relative_path": selected_fasta.relative_to(root).as_posix(),
                "container_path": f"/workspace/{selected_fasta.relative_to(root).as_posix()}",
                "sha256": run_file_digest(root, selected_fasta),
                "sequence_sha256": expected_sequence_sha,
            }
        )
    for item in artifacts[:64]:
        source = _resolve_run_artifact(root, item.get("path"))
        if selected_sequence and source.suffix.lower() in _FASTA_SUFFIXES:
            continue
        target = promoted_dir / source.name
        if target.exists() and target.resolve(strict=False) != source:
            target = promoted_dir / f"{source.stem}-{run_file_digest(root, source)[:10]}{source.suffix}"
        if source != target.resolve(strict=False):
            with read_run_file(root, source) as stream, replace_run_file(root, target) as out:
                digest = hashlib.sha256()
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    out.write(chunk)
                if digest.hexdigest() != item.get("sha256"):
                    raise ValueError("candidate artifact changed during transfer")
        promoted_artifacts.append(
            {
                "path": target.as_posix(),
                "relative_path": target.relative_to(root).as_posix(),
                "container_path": f"/workspace/{target.relative_to(root).as_posix()}",
                "sha256": run_file_digest(root, target),
            }
        )
    if not promoted_artifacts:
        raise ValueError("candidate artifacts could not be materialized for promotion")

    decision = {
        "decision_id": hashlib.sha256(
            f"{normalized_id}:{_utc_now()}:{actor}".encode("utf-8")
        ).hexdigest()[:16],
        "action": "promote",
        "candidate_id": normalized_id,
        "reason": str(reason).strip(),
        "evidence": list(dict.fromkeys(str(item).strip() for item in evidence if str(item).strip())),
        "review_verdict": "PASS",
        "actor": str(actor or "").strip(),
        "timestamp": _utc_now(),
        "artifacts": promoted_artifacts,
        "biosafety": dict(_load_manifest(root).get("biosafety") or {}),
    }
    decision_path = promoted_dir / "decision.json"
    write_run_json(root, decision_path, decision)
    candidate["stage"] = "promoted"
    candidate["promoted_at"] = decision["timestamp"]
    candidate["promotion_decision_id"] = decision["decision_id"]
    candidate["promoted_artifacts"] = promoted_artifacts
    candidate["updated_at"] = _utc_now()
    index["candidates"] = candidates
    index.setdefault("decisions", []).append(decision)
    save_candidate_index(root, index)
    return {"candidate": candidate, "decision": decision}


def _manifest_inputs(run_root: Path) -> list[dict[str, Any]]:
    payload = _load_manifest(run_root)
    return [
        dict(item)
        for item in list(payload.get("inputs") or [])
        if isinstance(item, dict)
    ] if isinstance(payload, dict) else []


def _load_manifest(run_root: Path) -> dict[str, Any]:
    path = run_root / "manifest.json"
    if not path.is_file():
        return {}
    try:
        payload = _read_json(path.parent, path)
    except (OSError, TypeError, ValueError):
        return {}
    return dict(payload) if isinstance(payload, dict) else {}

HINT = "- Use protein_candidate to register metrics, compare candidates, and create evidence-gated promotions."


def summarize(workspace, *, inspect=False):
    index = None
    if inspect:
        index = sync_candidate_index(workspace.workspace_root, input_resources=list(workspace.input_resources or []))
    return candidate_manifest_summary(workspace.workspace_root, index)


def tool_definition():
    from tcode_agent.types import ToolResult
    from tcode_agent.tools.base import ParameterSchema, Tool, ToolContext
    from tcode_agent.tools.capabilities import ToolCapability

    class ProteinCandidateParameters(ParameterSchema):
        action: str
        candidate_id: str | None = ""
        candidate_ids: list[str] | None = None
        artifact_paths: list[str] | None = None
        metrics: dict[str, Any] | None = None
        metric: str | None = ""
        direction: str | None = "max"
        evidence: list[str] | None = None
        reason: str | None = ""
        review_verdict: str | None = ""
        notes: str | None = ""


    def _protein_run_root(context: ToolContext) -> Path:
        extra = context.extra if isinstance(context.extra, dict) else {}
        resources = extra.get("resource_context")
        marker = resources.get("_workspace") if isinstance(resources, dict) else None
        if (not isinstance(marker, dict) or marker.get("strategy") != "protein_run"
                or marker.get("domain", "protein") != "protein" or not marker.get("run_root") or not extra.get("workdir")):
            raise ValueError("protein_candidate requires an active protein Run Workspace")
        run_root = Path(str(marker.get("run_root") or "")).expanduser().resolve(strict=True)
        workdir = Path(str(extra.get("workdir") or "")).expanduser().resolve(strict=True)
        manifest = _load_manifest(run_root)
        if (run_root != workdir or not manifest or manifest.get("domain", "protein") != "protein"
                or manifest.get("strategy") != "protein_run" or manifest.get("workspace_id") != marker.get("workspace_id")):
            raise ValueError("protein candidate registry does not match the active workspace")
        return run_root


    class ProteinCandidateTool(Tool):
        @property
        def id(self) -> str:
            return "protein_candidate"

        @property
        def description(self) -> str:
            return """Index, compare, register, and promote protein candidates in the active Run Workspace.

    Actions:
    - list: discover candidates from input/output FASTA artifacts and return the registry
    - register: attach metrics/evidence to a candidate using auditable input/output artifact paths
    - compare: rank registered/discovered candidates by a named numeric metric (direction=max|min)
    - promote: materialize one candidate under outputs/promoted; requires verifier/report/orchestrator role, review_verdict=PASS, reason, and evidence

    Never treat a narrative answer alone as a promoted candidate. Promotion always creates a decision ledger and hashed artifacts."""

        @property
        def parameters(self) -> type:
            return ProteinCandidateParameters

        async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
            parsed = ProteinCandidateParameters(**args)
            action = str(parsed.action or "").strip().lower()
            run_root = _protein_run_root(context)
            try:
                if action == "list":
                    index = sync_candidate_index(run_root)
                    payload: Any = index
                    title = "Protein candidates"
                elif action == "register":
                    if not str(parsed.candidate_id or "").strip():
                        raise ValueError("register requires candidate_id")
                    payload = register_candidate(
                        run_root,
                        candidate_id=str(parsed.candidate_id),
                        artifact_paths=list(parsed.artifact_paths or []),
                        metrics=dict(parsed.metrics or {}),
                        evidence=list(parsed.evidence or []),
                        notes=str(parsed.notes or ""),
                        actor=context.agent,
                    )
                    title = "Protein candidate registered"
                elif action == "compare":
                    payload = {
                        "metric": str(parsed.metric or ""),
                        "direction": str(parsed.direction or "max"),
                        "ranking": compare_candidates(
                            run_root,
                            metric=str(parsed.metric or ""),
                            direction=str(parsed.direction or "max"),
                            candidate_ids=list(parsed.candidate_ids or []),
                        ),
                    }
                    title = "Protein candidate comparison"
                elif action == "promote":
                    if not str(parsed.candidate_id or "").strip():
                        raise ValueError("promote requires candidate_id")
                    payload = promote_candidate(
                        run_root,
                        candidate_id=str(parsed.candidate_id),
                        reason=str(parsed.reason or ""),
                        evidence=list(parsed.evidence or []),
                        review_verdict=str(parsed.review_verdict or ""),
                        actor=context.agent,
                    )
                    title = "Protein candidate promoted"
                else:
                    raise ValueError("action must be one of: list, register, compare, promote")
            except (KeyError, OSError, PermissionError, TypeError, ValueError) as exc:
                return ToolResult(
                    title="Protein candidate",
                    output="",
                    error=str(exc),
                    metadata={
                        "protein_candidate": True,
                        "action": action,
                        "run_root": run_root.as_posix(),
                    },
                )

            index = load_candidate_index(run_root)
            output = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
            if len(output) > 24_000:
                output = output[:24_000] + "\n...[candidate registry truncated]"
            return ToolResult(
                title=title,
                output=output,
                metadata={
                    "protein_candidate": True,
                    "action": action,
                    "run_root": run_root.as_posix(),
                    "candidate_registry_path": (run_root / "candidates.json").as_posix(),
                    "candidate_count": len(index.get("candidates") or []),
                    "promoted_count": sum(
                        1
                        for item in list(index.get("candidates") or [])
                        if isinstance(item, dict) and item.get("stage") == "promoted"
                    ),
                },
            )

    return ProteinCandidateTool(), ToolCapability(
        "protein_candidate",
        side_effect_level="low",
        artifact_contract="file",
        supports_review=True,
        concurrency_safe=False,
        preferred_profiles=("protein-design", "orchestrated", "bio-safe"),
        tags=("protein", "artifact", "write"),
    )
