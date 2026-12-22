"""Account-selected release and workspace-scoped learning receipts."""

from __future__ import annotations

import json
import os
import time
from functools import lru_cache
from pathlib import Path

from ..atomic_storage import atomic_write_json, file_transaction
from . import experience
from .cases import benchmark
from .contrast import experiment
from .evolution import (
    MAX_COMPARISONS,
    MAX_STEPS,
    RETENTION,
    STEPS,
    choose,
    recent,
    release_id,
)
from .observations import digest, owner_of
from .policy import SCHEMA, Policy


class Conflict(ValueError):
    pass


def _equivalence_proof(record, origin, target, sample, proposal, goal_ref):
    # An affirmative decision is for this exact pair, delivery and material.
    return digest([record["key"], record["binding"], record["experience_id"], origin,
                   target, sample, proposal, goal_ref])


def _valid_equivalence(item):
    return (isinstance(item, dict) and set(item) == {"proof", "status", "tokens", "ms"}
            and isinstance(item["proof"], str) and len(item["proof"]) == 64
            and item["status"] in {"started", "unknown", "agreed", "different"}
            and type(item["ms"]) is int and item["ms"] >= 0
            and (type(item["tokens"]) is int and item["tokens"] > 0
                 or item["tokens"] is None and item["status"] in {"started", "unknown"}))


@lru_cache(maxsize=1)
def tested_release() -> tuple[str, dict]:
    """Pin the built-in candidate, labels and procedure text, never a model proposal."""
    report = experiment(benchmark())
    if not report["eligible"]:
        raise Conflict("本机对照未通过，已保留原设置")
    return release_id(report), report


def configure(tenant_id, user_id, mode, revision):
    from ..server.auth import rsi_preference

    release = ""
    if mode != "off":
        release, report = tested_release()
        if experiment(benchmark()) != report:
            raise Conflict("复验结果不一致，已保留原设置")
    return rsi_preference(tenant_id, user_id, mode=mode, revision=revision, release=release)


class Library:
    """Bound to an authenticated workspace, never a path supplied by an editor."""

    def __init__(self, session):
        owner = owner_of(session)
        if len(owner) != 3 or not getattr(session, "workdir", ""):
            raise Conflict("需要已绑定用户和工作区的会话")
        self.root = Path(session.workdir).resolve()
        self.owner = owner
        from .. import desktop_scope
        if desktop_scope.managed():
            bound = desktop_scope.logical_owner({**owner, "workdir": str(self.root)})
            desktop_scope.require((getattr(session, "metadata", None) or {}).get("workspace_generation") == bound["generation"])
            self.key = digest(bound)
        else:
            self.key = digest([str(self.root), owner])
        # Use the same trusted host root as the session store in managed mode.
        # Project files cannot supply a policy, approval or release scope.
        control = Path(os.environ.get("TCODE_WORKDIR") or self.root).resolve()
        self.path = control / ".tcode" / "learning" / ("improvement-" + self.key + ".json")

    def preference(self):
        from ..server.auth import rsi_preference
        return rsi_preference(self.owner["tenant_id"], self.owner["user_id"])

    def effective(self, state, preference):
        """Only the account can activate a release. Leave old workspace records untouched."""
        live = {**state, "rsi_revision": preference["revision"], "scope": "goals", "active": ""}
        if not preference["revision"] or preference["mode"] == "off":
            return live
        release, report = tested_release()
        if preference["release"] != release:
            raise Conflict("内置策略已更新，请在 RSI 设置中重新启用")
        row = {"id": release, "report": report, "state": "approved", "parent": ""}
        return {**live, "scope": "shadow" if preference["mode"] == "observe" else "all",
                "active": release, "versions": [row]}

    def current(self, expected):
        return (self.preference()["revision"] == expected.get("rsi_revision", 0)
                and self.read()["revision"] == expected["revision"])

    def read(self) -> dict:
        if self.path.resolve() != self.path or Path(str(self.path) + ".lock").is_symlink():
            raise Conflict("改进记录路径不可用")
        if not self.path.exists():
            return {"schema": SCHEMA, "owner": self.key, "revision": 0, "active": "",
                    "scope": "goals", "versions": [], "lessons": [], "history": []}
        try:
            if self.path.stat().st_size > 4_000_000:
                raise ValueError
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.pop("integrity") != digest(data):
                raise ValueError
            if (data["schema"] != SCHEMA or data["owner"] != self.key
                    or data["scope"] not in {"goals", "all", "shadow"}
                    or type(data["revision"]) is not int
                    or not all(isinstance(data[k], list) for k in ("versions", "lessons", "history"))):
                raise ValueError
            for row in data["versions"]:
                if row["checksum"] != digest([self.key, row["id"], row["parent"], row["report"]]):
                    raise ValueError
                policy = Policy(**row["report"]["policy"])
                if policy.fingerprint != row["report"]["fingerprint"]:
                    raise ValueError
            if not isinstance(data.get("experiments", []), list):
                raise TypeError
            for record in data.get("experiments", ()):
                self._check_record(record)
            experience.check_records(data.get("experience", []))
            from .jev import check_receipts
            check_receipts(data.get("jev", []))
            costs = data.get("review_costs", [])
            if (not isinstance(costs, list) or len(costs) > 1024 or any(
                    not isinstance(row, dict) or not isinstance(row["version"], str)
                    or row.get("decision", "legacy") not in experience.DECISIONS
                    or ("direction_conflict" in row and (row["direction_conflict"] is not True or row.get("decision") != "rejected"))
                    or type(row["at"]) not in (int, float) or type(row["ms"]) is not int or row["ms"] < 0
                    or not isinstance(row["key"], str) or (row["tokens"] is not None and
                    (type(row["tokens"]) is not int or row["tokens"] < 0)) for row in costs)):
                raise ValueError
            misses = data.get("missed_replies", {})
            if (not isinstance(misses, dict) or len(misses) > 60
                    or any(not isinstance(r, dict) or not isinstance(r["sample"], str)
                           or type(r["at"]) not in (int, float) for r in misses.values())):
                raise ValueError
            self.active(data)
            return data
        except (KeyError, TypeError, ValueError, RecursionError, AttributeError) as exc:
            raise Conflict("改进记录损坏或版本不兼容，已停用，原文件保留") from exc

    def _save(self, data):
        atomic_write_json(self.path, {**data, "integrity": digest(data)})

    @staticmethod
    def _check_record(record):
        memory = isinstance(record, dict) and record.get("phase") == "experience"
        if (not isinstance(record, dict) or not isinstance(record.get("recipe"), list)
                or (memory and (record["recipe"] or record["result"] != "reused" or record["calls"]
                                or not isinstance(record["experience_id"], str)))
                or (not memory and not 0 < len(record["recipe"]) <= MAX_STEPS)
                or not all(k in STEPS for k in record["recipe"])
                or record["phase"] not in {"discover", "validate", "reuse", "local", "experience"}
                or record["result"] not in {"reserved", "win", "tie", "loss", "expensive", "unknown",
                                             "local", "reused", "shadow"}
                or record["outcome"] not in {"pending", "verified", "unresolved", "unrated"}
                or ("write_bound" in record and (record["write_bound"] is not True or not memory
                                                   or not record["delivered"] or record["outcome"] != "verified"))
                or ("equivalence" in record and (not record.get("write_bound")
                                                 or not _valid_equivalence(record["equivalence"])))
                or ("corroboration" in record and (not record.get("write_bound")
                                                   or record["corroboration"] not in {"exact", "rule", "semantic"}))
                or (record.get("corroboration") == "semantic"
                    and record.get("equivalence", {}).get("status") != "agreed")
                or type(record["delivered"]) is not bool or type(record["at"]) not in (int, float)
                or not all(isinstance(record[k], str) for k in
                           ("key", "version", "environment", "task", "cue", "sample", "binding"))
                or type(record["calls"]) is not int or not 0 <= record["calls"] <= 3):
            raise ValueError("Invalid comparison record")

    def _live_records(self, expected):
        data = self.read()
        pref = self.preference()
        if (pref["mode"] != "auto" or pref["revision"] != expected.get("rsi_revision")
                or expected["revision"] != data["revision"] or not expected["active"]
                or self.effective(data, pref)["active"] != expected["active"]):
            raise Conflict("策略或设置已变更")
        return data, data.setdefault("experiments", [])

    def reserve_experience(self, state, *, identity, target, selected, binding, skipped=()):
        """Recheck rank and withdrawal under the same lock used to issue local advice."""
        self.read()
        with file_transaction(self.path):
            data, rows = self._live_records(state)
            key = digest([self.key, identity])
            eligible = (r for r in data.get("experience", []) if r["id"] not in skipped)
            row = experience.select(eligible, target)
            if (any(r["key"] == key for r in rows) or not row or row != selected
                    or target["version"] != state["active"]):
                return ""
            record = {"key": key, "version": state["active"], "environment": target["environment"], "task": target["task"],
                          "cue": "experience", "sample": digest(identity), "binding": binding, "phase": "experience",
                          "recipe": [], "parent": [], "at": time.time(), "result": "reused", "delivered": False, "outcome": "pending",
                          "calls": 0, "experience_id": row["id"]}
            self._check_record(record)
            data["experiments"] = [*rows[-239:], record]
            self._save(data)
            return key

    def record_shared_review(self, state, receipt):
        """A view of the original billed call. No extra debit or copied prompt."""
        self.read()
        with file_transaction(self.path):
            data, _ = self._live_records(state)
            costs = data.get("review_costs", [])
            if not any(c["key"] == receipt["key"] for c in costs):
                data["review_costs"] = [*costs[-1023:], dict(receipt, version=state["active"], at=time.time())]
                self._save(data)

    def reserve_equivalence(self, state, trial, applied, target, sample, proposal, goal_ref):
        """Do not spend a second request on the same trial, even after a restart."""
        self.read()
        with file_transaction(self.path):
            data, rows = self._live_records(state)
            record = next((r for r in rows if r["key"] == trial["key"] and r["binding"] == trial["binding"]
                           and r.get("experience_id") == applied["id"] == trial["experience_id"]
                           and r["version"] == state["active"] and r["environment"] == target["environment"]
                           and r["task"] == target["task"]), None)
            if (not record or not record.get("write_bound") or "equivalence" in record or "corroboration" in record
                    or not applied.get("goal_ref") or applied.get("origin") != "verified"
                    or applied not in data.get("experience", ())
                    or not experience._compatible(applied, target) or not experience._live(applied, time.time())
                    or not sample or sample in applied["samples"] or target["session"] in applied["sessions"]):
                return ""
            proof = _equivalence_proof(record, applied["goal_ref"], target, sample, proposal, goal_ref)
            record["equivalence"] = dict(proof=proof, status="started", tokens=None, ms=0)
            self._save(data)
            return proof

    def finish_equivalence(self, state, key, proof, receipt):
        self.read()
        with file_transaction(self.path):
            data, rows = self._live_records(state)
            record = next((r for r in rows if r["key"] == key), None)
            item = record.get("equivalence", {}) if record else {}
            if item.get("proof") != proof or item.get("status") != "started":
                return False
            item.update(receipt)
            self._check_record(record)
            self._save(data)
            return True

    def reserve_jev(self, state, key, phase, service, fingerprint):
        """One slot per goal and phase, even after a restart. No lock across network I/O."""
        from .jev import cooling_down
        self.read()
        with file_transaction(self.path):
            data, _ = self._live_records(state)
            rows = data.get("jev", [])
            prior = next((row for row in rows if row["key"] == key), None)
            if prior:
                if phase == "recall" and prior["status"] == "filtered" and prior.get("fingerprint") == fingerprint:
                    return "filtered"
                return "skip"
            now = time.time()
            skip = cooling_down(rows, service, now)
            row = {"key": key, "phase": phase, "service": service, "fingerprint": fingerprint,
                   "at": now, "version": state["active"], "status": "circuit" if skip else "started",
                   "tokens": None, "ms": 0, "cost": None}
            data["jev"] = [*rows[-511:], row]
            self._save(data)
            return "skip" if skip else "call"

    def finish_jev(self, state, key, status, ms, tokens, cost, *, reason=None, scores=None):
        self.read()
        with file_transaction(self.path):
            data, _ = self._live_records(state)
            row = next((r for r in data.get("jev", []) if r["key"] == key), None)
            if row and row["status"] == "started":
                row.update(status=status, ms=ms, tokens=tokens, cost=cost)
                if scores is not None:
                    row.update(reason=reason, scores=scores)
                self._save(data)

    def learn(self, state, *, target, sample, outcome, proposal, key="", binding="", reflection_id="", goal_ref=None,
              corroboration=""):
        """Only committed native reviews may issue feedback. An experiment is optional."""
        self.read()
        with file_transaction(self.path):
            data, records = self._live_records(state)
            if not target or target["version"] != state["active"]:
                return None
            applied = ""
            if key:
                record = next((r for r in records if r["key"] == key and r["binding"] == binding
                               and r["version"] == state["active"] and r["environment"] == target["environment"]
                               and r["task"] == target["task"]), None)
                if not record or not record["delivered"] or record["outcome"] != outcome:
                    return None
                applied = record.get("experience_id", "")
                if goal_ref and applied:
                    prior = next((r for r in data.get("experience", ()) if r["id"] == applied), None)
                    if (not record.get("write_bound") or "corroboration" in record or not prior
                            or prior["origin"] != "verified" or not prior["goal_ref"]
                            or prior["goal_ref"][0] == goal_ref[0] or not experience.safe_lesson(proposal)):
                        return None
                    if corroboration == "semantic":
                        item = record.get("equivalence", {})
                        if (item.get("status") != "agreed" or item["proof"] != _equivalence_proof(
                                    record, prior["goal_ref"], target, sample, proposal, goal_ref)):
                            return None
                    elif corroboration not in {"exact", "rule"} or "equivalence" in record:
                        return None
                if applied and any(r["id"] == applied and bool(r.get("goal_ref")) != bool(goal_ref)
                                   for r in data.get("experience", ())):
                    # Sharing a reminder between modes cannot transfer a vote.
                    applied = ""
            rows = data.setdefault("experience", [])
            changed = experience.update(rows, target, sample, applied=applied, outcome=outcome,
                                        proposal=proposal, reflection_id=reflection_id, goal_ref=goal_ref)
            if changed and applied and goal_ref and outcome == "verified":
                record["corroboration"] = corroboration
            experience.check_records(rows)
            self._save(data)
            return changed

    def reserve(self, state, *, identity, environment, task, cue, sample, choice, binding):
        """Atomically spend the one comparison opportunity before calling the provider."""
        self.read()
        with file_transaction(self.path):
            data, rows = self._live_records(state)
            key = digest([self.key, identity])
            if any(r["key"] == key for r in rows):
                return ""
            if any(r["version"] == state["active"] and r["environment"] == environment
                   and r["sample"] == sample and r["cue"] == cue and r["task"] == task
                   and r["at"] >= time.time() - RETENTION for r in rows):
                return ""
            # Another session may have rejected this suggestion while a tool was running.
            structured = "contract" in choice.recipe
            live = recent({**state, "experiments": rows}, environment, task, cue)
            if choose(live, cue, sample, structured=structured, local=choice.phase == "local") != choice:
                return ""
            if choice.phase not in {"local", "reuse"}:
                scope = [r for r in rows if r["version"] == state["active"] and r["environment"] == environment
                         and r["task"] == task and r["cue"] == cue and ("contract" in r["recipe"]) == structured
                         and r["at"] >= time.time() - RETENTION]
                if (sum(r["phase"] in {"discover", "validate"} for r in scope) >= MAX_COMPARISONS
                        or any(r["result"] == "reserved" and r["at"] >= time.time() - 60 for r in scope)):
                    return ""
            record = {
                "key": key, "version": state["active"], "environment": environment, "task": task,
                "cue": cue, "sample": sample, "binding": binding, "phase": choice.phase,
                "recipe": list(choice.recipe), "parent": list(choice.parent), "at": time.time(),
                "result": "reserved", "delivered": False, "outcome": "pending", "calls": 0,
            }
            self._check_record(record)
            data["experiments"] = [*rows[-239:], record]
            self._save(data)
            return key

    def note_missing_reply(self, state, scope, sample):
        """Keep only the latest independently rejected handoff for each compatible context."""
        self.read()
        with file_transaction(self.path):
            data, _ = self._live_records(state)
            now = time.time()
            misses = {k: r for k, r in data.get("missed_replies", {}).items()
                      if k != scope and 0 <= now - r["at"] <= RETENTION}
            newest = sorted(misses, key=lambda k: misses[k]["at"])[-59:]
            data["missed_replies"] = {**{k: misses[k] for k in newest}, scope: {"at": now, "sample": sample}}
            self._save(data)

    def settle(self, state, key, binding, *, result=None, costs=(), delivered=False, outcome=None, write_bound=False):
        """Record a measured contrast once. Only a bound native verdict may close it."""
        self.read()
        with file_transaction(self.path):
            data, rows = self._live_records(state)
            row = next((r for r in rows if r["key"] == key and r["binding"] == binding
                        and r["version"] == state["active"]), None)
            if not row or row["outcome"] != "pending":
                return False
            if result is not None:
                if row["result"] != "reserved" or result == "reserved":
                    return False
                # Never persist material, model output, tool arguments or grader rationale.
                usage = [{k: int(v) if v is not None else None for k, v in cost.items()
                          if k in {"tokens", "ms", "arm"}} for cost in costs]
                row.update(result=result, calls=len(usage), costs=usage, delivered=delivered)
            elif outcome in {"verified", "unresolved", "unrated"} and row["result"] != "reserved":
                row.update(outcome=outcome, delivered=row["delivered"] or delivered)
                if write_bound:
                    row["write_bound"] = True
            elif delivered and outcome is None and row["result"] in {"win", "reused", "local"}:
                if row["delivered"]:
                    return False
                row["delivered"] = True
            else:
                return False
            self._check_record(row)
            self._save(data)
            return True

    @staticmethod
    def measured(state):
        """Counts for this active version only. Eligibility is not a task success rate."""
        rows = [r for r in state.get("experiments", ()) if r["version"] == state["active"]
                and r["at"] >= time.time() - RETENTION]
        checks = [r["equivalence"] for r in rows if "equivalence" in r]
        return {
            "compared": sum(r["result"] in {"win", "loss", "tie", "expensive"} for r in rows),
            "reused": sum(r["result"] == "reused" and r["delivered"] for r in rows),
            "write_bound": sum(bool(r.get("write_bound")) for r in rows),
            "corroborated": sum(bool(r.get("corroboration")) for r in rows),
            "semantic_credits": sum(r.get("corroboration") == "semantic" for r in rows),
            "semantic_calls": len(checks),
            "semantic_tokens": sum(r["tokens"] or 0 for r in checks),
            "semantic_ms": sum(r["ms"] for r in checks),
            "semantic_unknown": sum(r["tokens"] is None for r in checks),
            "pending": sum(r["delivered"] and r["outcome"] == "pending" for r in rows),
            "unrated": sum(r["delivered"] and r["outcome"] == "unrated" for r in rows),
            "verified": sum(r["delivered"] and r["outcome"] == "verified" for r in rows),
            "unresolved": sum(r["delivered"] and r["outcome"] == "unresolved" for r in rows),
            "calls": sum(r["calls"] for r in rows),
        }

    @staticmethod
    def active(state: dict) -> Policy:
        if not state["active"]:
            return Policy()
        row = next((v for v in state["versions"] if v["id"] == state["active"]), None)
        if not row or row["state"] != "approved" or not row["report"]["eligible"]:
            raise Conflict("已启用的策略缺少有效审核")
        return Policy(**row["report"]["policy"])
