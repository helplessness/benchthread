"""Turn-local application of approved overlays. No tool/permission mutations."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..runtime.goal_source_followup import paper_keys, paper_pins
from ..runtime.source_receipts import LABELS, observed_source_records, source_url
from .evolution import family, local_material
from .library import Library
from .manager import LearningManager
from .observations import digest, observe, owner_of, receipt_state
from .policy import SCHEMA, Decision, Example, Inputs, Policy, Source, decide

_log = logging.getLogger(__name__)


def environment(agent, session) -> str:
    """An opaque compatibility key. Never persist endpoints, paths or model credentials."""
    from ..skill.manager import SkillManager

    model = getattr(agent, "_get_provider_model_id", lambda: "")()
    metadata = getattr(session, "metadata", None) or {}
    selection = str((metadata.get("harness") or {}).get("model_id") or metadata.get("model") or "")
    if not (model or selection):
        return ""
    catalog = SkillManager.catalog_snapshot()
    if catalog.get("active_workdir") and Path(catalog["active_workdir"]).resolve() != Path(session.workdir).resolve():
        return ""
    snapshot = getattr(agent, "_config_snapshot", None)
    configuration = getattr(snapshot, "config_fingerprint", None) or metadata.get("config_fingerprint", "")
    provider = getattr(agent, "provider", None)
    return digest([SCHEMA, selection, model, type(provider).__qualname__, getattr(provider, "model_ref", ""),
                   getattr(agent.agent_info, "name", ""), getattr(agent.agent_info, "tools", None),
                   getattr(agent.agent_info, "permission", None), catalog["snapshot_id"],
                   getattr(agent, "_execution_profile", None), configuration])[:24]


def _wiki_observation(meta: dict) -> str:
    """A selected page, notes, a claim and its live evidence are different inputs."""
    claims = meta.get("claims")
    if not isinstance(claims, list):
        return "locator"
    if (not claims or meta.get("status") == "archived" or any(
            not isinstance(row, dict) or row.get("effective_support_status") != "supported"
            or row.get("evidence_state") != "complete" or row.get("evidence_warnings")
            or not row.get("source_anchors") for row in claims)):
        return "uncertain"
    return "anchored"


def _named_sources(query):
    if re.search(r"例如|排除|不要查|\b(?:exclude|for example)\b", query, re.IGNORECASE):
        return set()
    pins = paper_pins(query)
    for raw in re.findall(r"https?://[^\s<>\"'，。！？、\]\}]+", query, re.IGNORECASE):
        url = source_url(raw.rstrip(".,;）)"))
        if url and not paper_pins(url):
            pins.add(("url", url))
    return pins


def frame(query: str, task: str, messages, *, stalled=False, unsupported=False, wiki_page=()) -> Inputs:
    trace = observe(messages)
    sources, targets = [], []
    checkpoint = False
    pins = _named_sources(query)
    wiki = "locator" if wiki_page else ""
    for message in messages:
        if getattr(message, "role", None) != "tool":
            continue
        for call in message.tool_calls or []:
            if receipt_state(call) != "completed":
                continue
            if call.tool_name == "goal_checkpoint":
                checkpoint = True
            if call.tool_name == "paper_wiki_get_page":
                meta = call.metadata or {}
                page = (meta.get("page_id"), meta.get("source_id") or "")
                if page[0] and (not wiki_page or page == wiki_page):
                    wiki = _wiki_observation(meta)
            for record in observed_source_records(call):
                url = record.get("url") or ""
                if url:
                    aliases = {url, record.get("landing_url"), *record.get("landing_urls", [])}
                    keys = paper_keys(record) | paper_pins(url) | {("url", s) for s in aliases if s}
                    targets.append(keys & pins)
                    sources.append(Source(str(len(sources)), record["level"], bool(targets[-1])))
    evidence = bool(unsupported or re.search(r"证据|文献|原文|论文|引用|核验|wiki|\bcitations?\b|\bevidence\b",
                                              query, re.IGNORECASE))
    # An ordinary CSV/JSON read isn't a failed attempt to obtain a paper.
    if local_material(query) and not pins:
        evidence = False
    return Inputs(
        task=task, query=query, sources=tuple(sources[-30:]), events=tuple(trace["events"]),
        checkpoint_only=checkpoint and not trace["events"],
        missing_source=bool(pins.difference(*targets[-30:])),
        stalled=stalled, wiki=wiki, needs_evidence=bool(evidence or wiki or sources or pins),
    )


def render_checks(policy: Policy, data: Inputs, result: Decision) -> str:
    """Shared by the native prompt and the optional paired model evaluation."""
    instructions = result.instructions()
    if result.source and policy.source != "native":
        item = next((s for s in data.sources if s.key == result.source), None)
        if item and item.level in LABELS:
            # Do not copy instructions, arbitrary URLs or source text into the system prompt.
            named = "用户指定来源的" if item.target else ""
            index = int(item.key) + 1 if item.key.isdecimal() else data.sources.index(item) + 1
            instructions.append(f"优先核对{named}{LABELS[item.level]}回执（来源序号 {index}）。")
    return "\n".join(f"- {line}" for line in instructions)


@dataclass
class TurnStudy:
    library: Library
    state: dict
    objective: str
    environment: str
    inputs: Inputs
    policy: Policy
    shadow: bool
    version: str
    previous: list = field(default_factory=list)
    start: str = ""
    trial: dict = field(default_factory=dict)
    differences: set = field(default_factory=set)
    delivered: set = field(default_factory=set)
    session_id: str = ""
    scope: tuple = ()
    owner: dict = field(default_factory=dict)
    skill_history: tuple | None = None
    recommendation: dict = field(default_factory=dict)
    wiki_page: tuple = ()
    goal_context: dict = field(default_factory=dict, repr=False)
    experience: dict = field(default_factory=dict, repr=False)
    replay_checked: bool = False

    @property
    def managed(self):
        return bool(self.state.get("rsi_revision") and self.state.get("active"))

    def record(self):
        return {
            "version": self.version, "fingerprint": self.policy.fingerprint,
            "environment": self.environment, "task": self.inputs.task,
            "shadow": self.shadow, "differences": sorted(self.differences),
            "trial": dict(self.trial), "delivered": sorted(self.delivered),
            "recommendation": self.recommendation,
        }

    def observe(self, decision: Decision, baseline: Decision, keys: tuple[str, ...]):
        for key in keys:
            if getattr(decision, key) != getattr(baseline, key):
                self.differences.add(key)

    def _skill_examples(self) -> tuple[Example, ...]:
        """At most one vote per prior session, even after retries/compaction."""
        if self.skill_history is not None:
            return self.skill_history
        votes = {}
        if self.environment and self.policy.skill == "experienced":
            prior = LearningManager._load_reflections(str(self.library.root), review_owner=self.owner)
            for item in sorted(prior, key=lambda row: row.updated_at, reverse=True):
                info = item.execution["strategy"]
                loaded = item.execution.get("skills", [])
                if (not item.success or item.session_id == self.session_id or not item.session_id
                        or info.get("shadow") or info.get("environment") != self.environment
                        or info.get("task") != self.inputs.task or len(loaded) != 1
                        or not LearningManager._scope_matches(item, scope_kind=self.scope[0], scope_key=self.scope[1])):
                    continue
                votes.setdefault(item.session_id, Example(item.id, self.inputs.task, tuple(item.toolchain),
                                                          tuple(loaded), True))
        self.skill_history = tuple(votes.values())
        return self.skill_history

    def recommendations(self, rows):
        if (self.policy.skill == "native" or len(rows) < 2
                or any(row.get("route_decision") != "clarify" for row in rows)):
            return rows
        try:
            data = replace(self.inputs, skills=tuple(rows), examples=self._skill_examples())
            choice = decide(self.policy, data)
            baseline = decide(Policy(), data)
        except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError, RecursionError) as exc:
            _log.warning("Skill comparison unavailable (%s), preserving router order", type(exc).__name__)
            return rows
        self.observe(choice, baseline, ("skill",))
        self.recommendation = {"native": digest(baseline.skill), "candidate": digest(choice.skill)}
        if self.shadow or not choice.skill or choice.skill == rows[0]["name"]:
            return rows
        return sorted(rows, key=lambda row: row["name"] != choice.skill)

    def select_examples(self, rows, limit):
        examples = []
        for row in rows:
            prior = row.execution.get("strategy") or {}
            task = prior.get("task") or row.task_type
            if self.managed:
                task = family(getattr(row, "goal", ""), task)
            examples.append(Example(row.id, task, tuple(row.toolchain)))
        self.inputs = replace(self.inputs, examples=tuple(examples), memory_limit=limit)
        result = decide(self.policy, self.inputs)
        self.observe(result, decide(Policy(), self.inputs), ("memory",))
        if self.shadow:
            return rows[:limit]
        return [entry for entry in rows if entry.id in result.memory]

    def guidance(self, messages) -> str:
        """Only suggest procedural checks. Never replay content from other tasks."""
        recent = []
        for item in reversed(messages):
            if item.role == "user":
                if item.id != self.start:
                    return ""  # New instructions or a compacted boundary.
                break
            recent.append(item)
        else:
            return ""
        data = frame(self.objective, self.inputs.task, [*self.previous, *reversed(recent)],
                     stalled=self.inputs.stalled and not recent, unsupported=self.inputs.needs_evidence,
                     wiki_page=self.wiki_page)
        result = decide(self.policy, data)
        if self.managed and result.tools != "pending":
            # Recovery advice is selected with the live outcome history at the provider boundary.
            result = replace(result, tools="")
        self.observe(result, decide(Policy(), data), ("tools", "source", "evidence"))
        if self.shadow:
            return ""
        if result.tools:
            self.delivered.add("tools")
        if result.evidence:
            self.delivered.add("source")
        return render_checks(self.policy, data, result)


def start_study(agent, session, objective: str, *, goal=False, previous=(), stalled=False,
                unsupported=False) -> TurnStudy | None:
    if (not session or len(owner_of(session)) != 3 or not getattr(session, "workdir", "")
            or Path(session.workdir).resolve() != Path(agent.workdir or "").resolve()):
        return None
    library = Library(session)
    preference = library.preference()
    if not preference["revision"] or preference["mode"] == "off":
        return None
    config = LearningManager._config(session.workdir, live=True)
    if not (config.enabled and config.adaptive_enabled):
        return None
    state = library.effective(library.read(), preference)
    if not state["active"]:
        return None
    task = LearningManager._infer_task_type(
        agent_name=agent.agent_info.name, goal=objective, toolchain=[])
    task = family(objective, task)
    metadata = session.metadata or {}
    context = ((metadata.get("goal_mode") or {}) if goal else metadata).get("wiki_context") or {}
    page = context.get("page") or {}
    if (context.get("schema") != "tcode.wiki-chat-context.v1"
            or (getattr(session, "parent_id", "") and not metadata.get("wiki_context_inherited"))):
        page = {}
    selection = (page["page_id"], page.get("source_id") or "") if page.get("page_id") else ()
    data = frame(objective, task, previous, stalled=stalled, unsupported=unsupported, wiki_page=selection)
    return TurnStudy(library, state, objective, environment(agent, session), data,
                     library.active(state), state["scope"] == "shadow", state["active"], list(previous),
                     session_id=session.id, scope=LearningManager._scope_from_agent(agent), owner=owner_of(session),
                     wiki_page=selection)


def bind_turn(agent, session, message, *, in_goal, supplied_contract):
    """Pin once, before prompt construction; a scope change affects the next turn."""
    agent._improvement = None
    meta = message.metadata or {}
    try:
        if in_goal:
            study = getattr(agent, "_goal_improvement", None)
            if study is None:
                return
            # Goal preparation can yield while settings or workspace ownership change.
            config = LearningManager._config(session.workdir, live=True)
            if (not config.enabled or not config.adaptive_enabled
                    or study.session_id != session.id or study.owner != owner_of(session)
                    or study.library.root != Path(session.workdir).resolve()
                    or not study.library.current(study.state)):
                return
        elif (meta.get("internal") or meta.get("async_completion_receipt") or supplied_contract
              or meta.get("subtask_resume_origin") or not message.content):
            return
        else:
            study = start_study(agent, session, message.content)
        if study is not None:
            study.start = message.id
            agent._improvement = study
    except Exception as exc:  # noqa: BLE001 - fail open to native prompts without logging user data
        _log.warning("Unavailable improvement policy (%s); using the native turn", type(exc).__name__)


def shadow_report(session, state):
    """Observed decisions on native turns, never a counterfactual task score."""
    if not state["active"]:
        return None
    try:
        entries = LearningManager._load_reflections(session.workdir, review_owner=owner_of(session))
        fingerprint = Library.active(state).fingerprint
        seen = set()
        counts = {"turns": 0, "verified": 0, "changed": 0, "comparable": 0, "native": 0, "candidate": 0,
                      "differences": {"skill": 0, "tools": 0, "memory": 0, "source": 0, "delivery": 0}}
        for row in entries:
            strategy = row.execution.get("strategy") or {}
            key = row.session_id, row.verification_ref.get("message_id")
            if (not strategy.get("shadow") or strategy.get("version") != state["active"]
                    or strategy.get("fingerprint") != fingerprint or key in seen or not all(key)):
                continue
            seen.add(key)
            counts["turns"] += 1
            changed = set(strategy.get("differences", []))
            if "evidence" in changed:
                changed.add("source")
            counts["changed"] += int(bool(changed))
            for name in counts["differences"]:
                counts["differences"][name] += int(name in changed)
            if not row.success:
                continue
            counts["verified"] += 1
            loaded = row.execution.get("skills", [])
            first = strategy.get("recommendation") or {}
            if len(loaded) == 1 and first.get("native") and first.get("candidate"):
                counts["comparable"] += 1
                for name in ("native", "candidate"):
                    counts[name] += int(first[name] == digest(loaded[0]))
        return counts
    except (OSError, ValueError, TypeError, AttributeError):
        _log.warning("Shadow observation summary unavailable", exc_info=True)
        return None
