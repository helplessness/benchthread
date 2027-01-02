"""Transport-independent workflow admission for native Web and AG-UI.

Keep discovery, applicability and run creation here, not in a frontend adapter.
The existing workflow executor owns stages, tools, retries and acceptance.
Imports of app are lazy while the legacy executor is being modularized.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from importlib import import_module
from typing import Any

from ..maintenance.runtime import background_allowed
from ..message_context import is_completed_text_exchange
from ..session.manager import Session


_SMALL_TALK = re.compile(
    r"(?:请问[，,\s]*)?(?:[你您]好[呀啊吗]?|你?在(?:吗|不在)|你是谁|你叫什么名字|(?:最近|今天)(?:过得)?怎么样|"
    r"早安|晚安|(?:早上|中午|下午|晚上)好|你是(?:什么|哪个)模型|你(?:能|会)(?:帮我)?做些?什么|"
    r"谢谢你?(?:啦|的(?:回答|帮助))?|辛苦了|thanks a lot|hey|hi there|"
    r"good (?:morning|evening|night)|how are you(?: doing)?(?: today)?|who are you|"
    r"what (?:can you do|model are you))[!！?？。.\s]*", re.I,
)
# A literal answer can be preceded by a prohibition, but an arbitrary job
# followed by "only reply OK" is still a job.
_LITERAL_REPLY = re.compile(
    r"(?:(?:请)?(?:只|仅)(?:需|要)?(?:单独|直接|原样)?(?:回复|回答|输出|写|说)|"
    r"(?:please\s+)?(?:only\s+reply|reply\s+only)(?:\s+with)?)\s*[:：]?\s*"
    r'(?:“[^”]{1,100}”|「[^」]{1,100}」|"[^"]{1,100}"|[a-z0-9_-]{1,32}|好[的呀]?|已?收到|谢谢)[。.!！]?$', re.I,
)
_REPLY_CONSTRAINTS = re.compile(
    r"(?:(?:这是|本次是)(?:一[次轮个])?只读的?(?:界面|对话|消息)?(?:检查|验收|测试)[，,。.!！]\s*)?"
    r"(?:(?:请)?(?:不要|不用|无需|禁止|不使用)(?:调用|使用)?(?:任何)?工具"
    r"(?:(?:、|和|或)(?:读写|读取|修改|写入|访问)(?:文件|目标|网络|工作区))*"
    r"|without tools|do not (?:use|call) any tools)[，,。.;；]\s*", re.I,
)
_CLARIFY_REPLY = re.compile(
    r"(?:(?:请问|请|麻烦)?(?:为什么呢?|这是什么意思|换个说法|再?举个例子|"
    r"再?解释(?:一下|下)?(?:(?:刚才|上一步|上一条|上一个|你)的(?:答案|回答|答复|例子|算式|公式))?)|"
    r"why|(?:please |can you |could you )?(?:give (?:another|an) example|"
    r"explain (?:that|it|your (?:last |previous )?answer)))[?？。.!！]*", re.I,
)


def _standalone_chat(message: str) -> bool:
    """Recognize a whole, self-contained reply. Unknown requests keep semantic discovery."""
    from ..context.tool_router import ToolDefinitionRouter
    from ..task.outcome_planner import OutcomeContractPlanner

    text = str(message or "").strip()
    if (not 0 < len(text) <= 320 or len(text.splitlines()) != 1
            or re.search(r"工作流|流程|编排|模板|\b(?:workflow\w*|dag)\b|://|^/", text, re.I)):
        return False
    text = re.sub(r"^(?:你好|您好|请问|hello|hi)[，,！!。.\s]+(?=\w)", "", text, flags=re.I)
    if _CLARIFY_REPLY.fullmatch(text):
        return False
    if _SMALL_TALK.fullmatch(text):
        return True
    reply = _LITERAL_REPLY.search(text)
    if reply:
        prefix = text[:reply.start()]
        if prefix and not _REPLY_CONSTRAINTS.fullmatch(prefix):
            return False
    elif not OutcomeContractPlanner.is_standalone_question(text):
        return False
    categories = ToolDefinitionRouter().categories_for(messages=[], goal=text)
    return not set(categories).difference({"text", "memory"})


def _clarifies_chat(message: str, session: Session | None, session_id: str) -> bool:
    """Use only the adjacent delivered text pair, never search older history or chain hints."""
    if (not session or len(message) > 100 or not _CLARIFY_REPLY.fullmatch(message.strip())
            or session.id != session_id or len(session.messages or ()) < 2):
        return False
    last = session.metadata.get("last_turn")
    if (session.metadata.get("active_turn") or not isinstance(last, dict) or last.get("state") != "completed"
            or last.get("agent") != "build" or last.get("iteration") != 1):
        return False
    extra = last.get("extra")
    plan = extra.get("outcome_plan") if isinstance(extra, dict) else None
    if not isinstance(plan, dict) or plan.get("level") != "V0" or plan.get("formal_verification") is not False:
        return False
    question, answer = session.messages[-2:]
    return (last.get("user_message_id") == question.id and last.get("final_message_id") == answer.id
            and is_completed_text_exchange(question, answer)
            and answer.verification.get("required_proof_level") == "P0" and _standalone_chat(question.content))


def _routing_allowed() -> bool:
    # A site-result continuation is an already authorized, receipt-only turn.
    # Even selecting a workflow would send a second prompt to a different provider.
    from ..runtime.async_resume import active_resume

    return not (active_resume.get() or {}).get("site_guard") and background_allowed()


async def discover_workflow(*, workdir, session_id, message, requested_agent_name="", resource_context=None,
                            owner_kwargs=None, image_question=False, plain_text_chat=False, previous_session=None):
    if not _routing_allowed():
        from ..workflow.router import WorkflowRouteDecision
        return WorkflowRouteDecision(should_start=False)
    runtime = import_module("tcode_agent.server.app")
    from ..runtime.workspace_registry import bind_plugin_workspace

    bind_plugin_workspace(workdir)
    ready = await runtime.wait_for_plugin_warmup(
        workdir, timeout=runtime.plugin_request_wait_seconds(),
    )
    decision = runtime.detect_workflow_route(
        message, resource_context=resource_context,
        requested_agent_name=requested_agent_name, workdir=workdir,
    )
    # Registry evidence can keep a turn on the full path. Its absence never
    # excludes a free-form task from the catalog or grants execution authority.
    optional = ready and not decision.should_start and not decision.signals.get("explicit_workflow_candidates")
    chat_source = ""
    classify_advice = False
    if (optional and plain_text_chat and not resource_context and requested_agent_name in {"", "build"}
            and not decision.signals.get("force_new_run") and not decision.signals.get("workflow_trigger_match")):
        if _standalone_chat(message):
            chat_source = "standalone_chat"
        elif _clarifies_chat(message, previous_session, session_id):
            chat_source = "chat_clarification"
        else:
            from ..task.outcome_planner import chat_advice_candidate

            classify_advice = chat_advice_candidate(message)
    if (optional and (image_question or chat_source)
            and not runtime._active_workflow_run_for_session(session_id=session_id, workdir=workdir)):
        if image_question:
            decision.signals["image_question"] = True
        else:
            # A skipped search cannot establish that no template matches.
            decision.signals["workflow_discovery"] = {
                "status": "skipped", "source": chat_source, "coverage_complete": False,
            }
    elif ready:
        decision = await runtime._refine_workflow_route_with_model(
            workdir=workdir, session_id=session_id, message=message,
            requested_agent_name=requested_agent_name,
            heuristic_decision=decision, resource_context=resource_context,
            # The first Web turn can precede SessionManager.create. Use the
            # authenticated scope without creating a second conversation.
            usage_session=Session(id=session_id, workdir=workdir, **owner_kwargs) if owner_kwargs else None,
            **({"classify_advice": True} if classify_advice else {}),
        )
    else:
        decision.should_start = False
        decision.signals["workflow_discovery"] = {
            "status": "catalog_loading", "coverage_complete": False,
        }
    return runtime.guard_approval_route(
        decision, requested_agent_name, workdir=workdir, message=message,
    )


def resume_workflow_route(*, decision, session_id, workdir, message, requested_agent_name=""):
    if not _routing_allowed():
        return decision
    runtime = import_module("tcode_agent.server.app")

    active = runtime._active_workflow_run_for_session(session_id=session_id, workdir=workdir)
    if (active is None or decision.should_start or decision.intent_family == "brainstorm"
            or not runtime.should_auto_route_workflow_follow_up(message, active)):
        return decision
    # A resume command does not replace an earlier run's recorded user inputs.
    payload = {}
    return replace(
        decision, should_start=True, intent=active.template_key, template_key=active.template_key,
        reason=f"继续未完成 workflow run {active.run_id}", input_payload=payload,
        recommended_agent=runtime._workflow_recommended_primary_agent(active, fallback=requested_agent_name or "build"),
        should_delegate_to_recommended_agent=False,
    )


@dataclass
class WorkflowAdmission:
    decision: Any
    run: Any = None
    declined_decision: Any = None


async def prepare_workflow(*, session_id, workdir, message, decision, agent,
                           owner_kwargs, question_handler):
    """One admission policy for every native harness transport; no silent fallback on error."""
    if not _routing_allowed():
        if decision.should_start:
            raise ValueError("workflow_disabled")
        return WorkflowAdmission(decision)
    runtime = import_module("tcode_agent.server.app")

    runtime._inject_workflow_discovery_instruction(agent, decision=decision)
    if not decision.should_start:
        return WorkflowAdmission(decision)
    force_new_run = bool((decision.signals or {}).get("force_new_run"))
    existing = None if force_new_run else runtime._active_workflow_run_for_session(
        session_id=session_id, workdir=workdir, template_key=decision.template_key,
    )
    if existing is None:
        template = runtime.WorkflowTemplateRegistry.get(decision.template_key)
        if template is None:
            raise ValueError(f"workflow template not found: {decision.template_key}")
        assessment = await runtime.assess_workflow_applicability(
            template, user_request=str(message or "").strip(),
            input_payload=dict(decision.input_payload or {}), provider=getattr(agent, "provider", None),
            usage_session=Session(id=session_id, workdir=workdir, **owner_kwargs) if owner_kwargs else None,
        )
        applicability = assessment.to_dict()
    else:
        applicability = dict((existing.metadata or {}).get("applicability") or {})
    source = ""
    if existing is None and (applicability.get("requires_confirmation")
                             or runtime._workflow_auto_route_needs_confirmation(decision)
                             or callable(getattr(agent, '_goal_checkpoint_callback', None))):
        confirmed = await runtime._confirm_workflow_auto_route(
            session_id=session_id, workdir=workdir, decision=decision,
            question_handler=question_handler, applicability_assessment=applicability,
        )
        if not confirmed:
            declined = replace(decision, should_start=False, intent="workflow_declined",
                               intent_family="domain_task", missing_required=[])
            return WorkflowAdmission(replace(declined, template_key=""), declined_decision=declined)
        source = "user_override" if applicability.get("requires_confirmation") else "user_start_confirmation"
    run = runtime._select_or_create_auto_workflow_run(
        session_id=session_id, workdir=workdir, decision=decision, message=message,
        owner_kwargs=owner_kwargs, applicability_assessment=applicability,
        applicability_confirmed=bool(source), applicability_confirmation_source=source,
    )
    runtime.ServerState.sessions[session_id]["active_workflow_run_id"] = run.run_id
    return WorkflowAdmission(decision, run=run)
