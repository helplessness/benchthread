"""HTTP boundary for optional research features. Identity comes from the workspace context."""
from __future__ import annotations

import asyncio
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError

from ..research import discovery, execution, handoff, method_reviews, protocols, provenance, questions, replay as comparison
from ..research.execution_contract import ExecutionChoice, ExecutionPreference, PrepareExecution, PrepareQuestion, QuestionChoice
from ..research import finding_journey, history_findings
from ..research.analysis_work import analyses
from ..research.autonomy import UpdateAutonomy, UpdateReminder, UpdateSuggestions
from . import research_access, research_delivery
from ..research.delivery import DeliveryReceipt, Presence
from ..research.config import load_research_settings
from ..research.decision_models import (
    DecisionPreview, DecisionRecord, DecisionReview, FirstQuestion, Material, PlanConfirm, PlanDraft, QuestionAction,
    TrackQuestion,
)
from ..research.decision_service import DecisionService
from ..research.decision_store import Conflict
from ..research.notifications import NoticeAction, NoticeInbox, ReadAll
from ..research.paper_queries import PaperAction
from ..research.study_pack import Build as StudyBuild

async def _private_response(response: Response):
    # A past grant can expire while the user is looking at this question.
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(_private_response)])
PROJECT = "/projects/{research_id}"


def owner(request):
    from .research_api import _experiment_owner, _workspace_context
    return _experiment_owner(_workspace_context(request))


def service(request, research_id):
    return DecisionService(research_id=research_id, **owner(request))


async def invoke(fn, *args, **kwargs):
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, "记录不存在或当前不可用") from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (Conflict, sqlite3.IntegrityError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, Conflict) else "版本冲突，请刷新后重试") from exc
    except ValidationError as exc:
        raise HTTPException(422, "请核对研究条件和引用") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "暂时无法核对研究数据，请保留草稿并重试") from exc


@router.get("/autonomy")
async def autonomous_settings(request: Request):
    return await invoke(research_access.autonomous_view, research_access.account(request))


@router.patch("/autonomy")
async def change_autonomy(request: Request, payload: UpdateAutonomy):
    return await invoke(research_access.change, research_access.account(request), payload)


@router.patch("/suggestions")
async def change_suggestions(request: Request, payload: UpdateSuggestions):
    return await invoke(research_access.change, research_access.account(request), payload)


@router.get("/notice-preferences")
async def reminder_settings(request: Request):
    control = research_access.account(request)
    return await invoke(research_access.reminder_view, control,
                        channel_info=research_access.reminder_channel(control)["channel_info"])


@router.patch("/notice-preferences")
async def change_reminders(request: Request, payload: UpdateReminder):
    control = research_access.account(request)
    return await invoke(research_access.change, control, payload, **research_access.reminder_channel(control, payload))


@router.get(PROJECT + "/analyses")
async def analysis_history(research_id: str, request: Request, question_id: str = "", decision_id: str = "",
                           cursor: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    store = service(request, research_id).store
    result = await invoke(analyses, store, cursor=cursor, limit=limit, question_id=question_id, decision_id=decision_id)
    if not cursor and research_access.auth.current_user_from_request(request) and research_access.auth.auth_required():
        try:
            result["budget"] = await asyncio.to_thread(research_access.project_status,
                                                       research_access.account(request), store)
        except (ValueError, LookupError, OSError, HTTPException, sqlite3.Error):
            # Reading historical analyses must survive a revoked or unreadable grant.
            result["budget"] = {"blocked": "grant_changed"}
    return result


@router.post("/first-question")
async def first_question(request: Request, payload: FirstQuestion):
    return await invoke(DecisionService.start_with_question, owner(request), payload)


@router.get(PROJECT + "/questions")
async def list_questions(research_id: str, request: Request, cursor: int = Query(0, ge=0),
                         limit: int = Query(25, ge=1, le=100), state: str = ""):
    return await invoke(questions.list_questions, service(request, research_id).store,
                        cursor=cursor, limit=limit, state=state)


@router.get(PROJECT + "/questions/{qid}")
async def question_detail(research_id: str, qid: str, request: Request):
    return await invoke(questions.detail, service(request, research_id).store, qid)


@router.get(PROJECT + "/report")
@router.get(PROJECT + "/questions/{qid}/report")
async def study_report(research_id: str, request: Request, qid: str = ""):
    from ..research.study_report import project
    return await invoke(project, service(request, research_id).store, qid)


@router.get(PROJECT + "/report/pack")
@router.get(PROJECT + "/questions/{qid}/report/pack")
async def preview_report(research_id: str, request: Request, binding: str = Query(..., min_length=1, max_length=128),
                         qid: str = ""):
    from ..research.study_pack import preview
    return await invoke(preview, service(request, research_id).store, qid, binding=binding)


@router.post(PROJECT + "/report/pack")
@router.post(PROJECT + "/questions/{qid}/report/pack")
async def build_report(research_id: str, request: Request, payload: StudyBuild, qid: str = ""):
    from ..research.study_pack import build
    return await invoke(build, service(request, research_id).store, qid, payload)


@router.get(PROJECT + "/questions/{qid}/inquiry")
async def inquiry_history(research_id: str, qid: str, request: Request,
                          revision: int = Query(..., ge=1), through: int = Query(0, ge=0),
                          before: int = Query(0, ge=0), limit: int = Query(6, ge=1, le=12)):
    from ..research.inquiry_view import page
    return await invoke(page, service(request, research_id).store, qid, revision=revision,
                        before=before, through=through, limit=limit)


@router.post(PROJECT + "/questions/{qid}/inquiry/literature")
async def inquiry_literature(research_id: str, qid: str, request: Request, payload: PaperAction):
    from ..research.paper_queries import action
    return await invoke(action, service(request, research_id).store, qid, payload)


@router.get(PROJECT + "/questions/{qid}/inquiry/literature/{key}/pdf")
async def inquiry_paper(research_id: str, qid: str, key: str, request: Request,
                        revision: int = Query(..., ge=1), highlight: bool = True):
    from ..research.paper_queries import paper_preview
    data, marked = await invoke(
        paper_preview, service(request, research_id).store, qid, key, revision, highlight
    )
    return Response(data, media_type="application/pdf", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": 'inline; filename="research-source.pdf"',
        "X-Research-Highlight": "1" if marked else "0",
        "X-Content-Type-Options": "nosniff",
    })


@router.get(PROJECT + "/questions/{qid}/inquiry/{position}/sources/{index}")
async def inquiry_source(research_id: str, qid: str, position: int, index: int, request: Request,
                         revision: int = Query(..., ge=1)):
    from ..research.inquiry_view import source
    return await invoke(source, service(request, research_id).store, qid, position, index,
                        revision=revision)


@router.post(PROJECT + "/questions")
async def track(research_id: str, request: Request, payload: TrackQuestion):
    return await invoke(service(request, research_id).track, payload)


@router.post(PROJECT + "/questions/{qid}/actions")
async def question_action(research_id: str, qid: str, request: Request, payload: QuestionAction):
    return await invoke(service(request, research_id).question_action, qid, payload)


@router.get(PROJECT + "/research-plans")
async def plan_detail(research_id: str, request: Request, revision: int = Query(0, ge=0)):
    return await invoke(service(request, research_id).current_plan, revision)


@router.post(PROJECT + "/research-plans/preview")
async def preview_plan(research_id: str, request: Request, payload: PlanDraft):
    return await invoke(service(request, research_id).preview_plan, payload)


@router.post(PROJECT + "/research-plans/compare")
async def compare_plan(research_id: str, request: Request, payload: comparison.Shadow):
    return await invoke(comparison.compare, service(request, research_id), payload)


@router.post(PROJECT + "/research-plans/confirm")
async def confirm_plan(research_id: str, request: Request, payload: PlanConfirm):
    return await invoke(service(request, research_id).confirm, payload)


@router.post(PROJECT + "/decision-inputs")
async def save_input(research_id: str, request: Request, payload: Material):
    app = service(request, research_id)
    session = None
    if payload.goal and not payload.goal.record_id:
        from .goal_api import scoped_session
        session, _ = await scoped_session(request, payload.goal.session_id, app.store.workspace_id)
    return await invoke(app.save_input, payload, session)


@router.get(PROJECT + "/decision-inputs")
async def inputs(research_id: str, request: Request, question_id: str = "", experiment_id: str = "",
                 cursor: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    return await invoke(service(request, research_id).inputs, question_id=question_id,
                        experiment_id=experiment_id, cursor=cursor, limit=limit)


@router.get(PROJECT + "/decision-inputs/{input_id}")
async def get_input(research_id: str, input_id: str, request: Request):
    return await invoke(service(request, research_id).inputs, input_id=input_id)


@router.post(PROJECT + "/route-decisions/preview")
async def preview(research_id: str, request: Request, payload: DecisionPreview):
    return await invoke(service(request, research_id).preview, payload)


@router.post(PROJECT + "/route-decisions")
async def record(research_id: str, request: Request, payload: DecisionRecord):
    return await invoke(service(request, research_id).record, payload)


@router.get(PROJECT + "/route-decisions")
async def decisions(research_id: str, request: Request, question_id: str = "", experiment_id: str = "",
                    cursor: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    return await invoke(service(request, research_id).decisions, cursor=cursor, limit=limit,
                        question_id=question_id, experiment_id=experiment_id)


@router.get(PROJECT + "/route-decisions/{decision_id}")
async def decision_detail(research_id: str, decision_id: str, request: Request):
    return await invoke(service(request, research_id).decisions, decision_id=decision_id)


@router.get(PROJECT + "/route-decisions/{decision_id}/replay")
async def reproduce(research_id: str, decision_id: str, request: Request):
    return await invoke(comparison.historical_decision, service(request, research_id).store, decision_id)


@router.post(PROJECT + "/route-decisions/{decision_id}/review")
async def review(research_id: str, decision_id: str, request: Request, payload: DecisionReview):
    app = service(request, research_id)
    if payload.action == "accept":
        from .goal_decision import verify_review
        try:
            await verify_review(app, decision_id)
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, "记录不存在或当前不可用") from exc
    return await invoke(app.review, decision_id, payload)


@router.get(PROJECT + "/research-events")
async def events(research_id: str, request: Request, after: int = Query(0, ge=0), through: int = Query(0, ge=0),
                 limit: int = Query(100, ge=1, le=500)):
    return await invoke(questions.changes, service(request, research_id).store, after=after, through=through, limit=limit)


@router.post(PROJECT + "/research-events/replay")
async def replay(research_id: str, request: Request, through: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    app = service(request, research_id)
    await invoke(app.require)
    return await invoke(questions.changes, app.store, through=through, limit=limit, replay=True)


@router.post("/notice-deliveries/claim")
async def desktop_claim(request: Request, payload: Presence):
    return await invoke(research_delivery.desktop_claim, research_access.account(request), payload)


@router.post("/notice-deliveries/receipt")
async def desktop_receipt(request: Request, payload: DeliveryReceipt):
    return await invoke(research_delivery.desktop_receipt, research_access.account(request), payload)


@router.get("/notice-brief")
async def notice_brief(request: Request, delivery_id: str = Query("", max_length=100),
                       section: str = Query("", pattern="^(pending|impact|stopped|progress|)$"),
                       offset: int = Query(0, ge=0)):
    identity = owner(request)
    control = research_access.account(request) if research_access.auth.auth_required() else None
    from ..research.study_report import available
    data = await invoke(research_delivery.brief, identity, control, delivery_id, section=section, offset=offset)
    reports = [] if delivery_id or section else await invoke(available, identity)
    return {**data, "reports": reports} if reports else data


@router.get("/notices")
async def inbox(request: Request, research_id: str = "", cursor: int = Query(0, ge=0),
                limit: int = Query(50, ge=1, le=200)):
    identity = owner(request)
    zone = "UTC"
    if research_access.auth.current_user_from_request(request) and research_access.auth.auth_required():
        control = research_access.account(request)
        cfg, _, _, _ = await invoke(control.preferences, "reminder")
        zone = cfg.timezone
    return await invoke(NoticeInbox(**identity).list, research_id=research_id, cursor=cursor, limit=limit,
                        time_zone=zone)


@router.get("/notices/{notice_id}")
async def notice_detail(notice_id: str, request: Request):
    return await invoke(NoticeInbox(**owner(request)).list, notice_id=notice_id)


@router.post("/notices/read-all")
async def read_all(payload: ReadAll, request: Request):
    return await invoke(NoticeInbox(**owner(request)).read_all, payload)


@router.post("/notices/{notice_id}/actions")
async def notice_action(notice_id: str, payload: NoticeAction, request: Request):
    return await invoke(NoticeInbox(**owner(request)).action, notice_id, payload)


def verified_store(request, research_id):
    control = research_access.account(request)
    store = service(request, research_id).store
    if store.scope[:2] != control.owner:
        raise HTTPException(403, "当前账号已变化")
    return store


@router.get(PROJECT + "/history-review")
async def history_review(research_id: str, request: Request, after: int = Query(0, ge=0),
                         before: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)):
    return await invoke(history_findings.overview, verified_store(request,research_id),
                        after=after,before=before,limit=limit)


@router.get(PROJECT + "/history-review/{finding_id}")
async def history_detail(research_id: str, finding_id: str, request: Request):
    return await invoke(history_findings.detail, verified_store(request,research_id),finding_id)


@router.get(PROJECT + "/history-review/{finding_id}/sources/{ref_id}")
async def history_origin(research_id: str, finding_id: str, ref_id: str, request: Request):
    return await invoke(history_findings.detail, verified_store(request,research_id),finding_id,ref_id=ref_id)


@router.post(PROJECT + "/history-review/{finding_id}/display")
async def history_display(research_id: str, finding_id: str, request: Request, payload: finding_journey.Exposure):
    return await invoke(finding_journey.exposed, verified_store(request, research_id), finding_id, payload)


@router.post(PROJECT + "/history-review/{finding_id}/actions")
async def history_action(research_id: str, finding_id: str, request: Request, payload: history_findings.Action):
    return await invoke(history_findings.act, verified_store(request,research_id),finding_id,payload)


@router.get(PROJECT + "/execution")
async def execution_detail(research_id: str, request: Request, decision_id: str = Query("", max_length=200)):
    return await invoke(execution.view, verified_store(request, research_id), decision_id=decision_id)


@router.get(PROJECT + "/execution/audit")
async def audit_execution(research_id: str, request: Request, run_id: str = Query("", max_length=200)):
    from ..research.pilot_stats import overview
    return await invoke(overview, verified_store(request, research_id), run_id=run_id)


@router.post(PROJECT + "/execution/prepare")
async def propose_execution(research_id: str, request: Request, payload: PrepareExecution | PrepareQuestion):
    return await invoke(execution.prepare, verified_store(request, research_id), payload)


@router.post(PROJECT + "/execution/actions")
async def choose_execution(research_id: str, request: Request, payload: ExecutionChoice | QuestionChoice):
    return await invoke(execution.respond, verified_store(request, research_id), payload)


@router.patch(PROJECT + "/execution/preferences")
async def execution_preference(research_id: str, request: Request, payload: ExecutionPreference):
    return await invoke(execution.configure, verified_store(request, research_id), payload)


@router.get(PROJECT + "/methods")
async def methods(research_id: str, request: Request, experiment_id: str = Query(..., min_length=1, max_length=200),
                  dataset_id: str = Query("", max_length=200), offset: int = Query(0, ge=0, le=2000),
                  kind: str = Query("", max_length=40)):
    return await invoke(protocols.detail, service(request, research_id).store, experiment_id, dataset_id=dataset_id,
                        offset=offset, kind=kind)


@router.post(PROJECT + "/methods/protocols")
async def register_design(research_id: str, request: Request, payload: protocols.Register):
    return await invoke(protocols.register, service(request, research_id).store, payload)


@router.post(PROJECT + "/methods/datasets")
async def review_readings(research_id: str, request: Request, payload: protocols.Dataset):
    return await invoke(protocols.save, service(request, research_id).store, payload)


@router.get(PROJECT + "/methods/datasets/{key}/original")
async def original_dataset(research_id: str, request: Request, key: str):
    from fastapi.responses import Response
    data, name = await invoke(protocols.original, service(request, research_id).store, key)
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store",
                             "X-Content-Type-Options": "nosniff"})


@router.post(PROJECT + "/methods/notes")
async def review_experience(research_id: str, request: Request, payload: protocols.ReviewNote):
    return await invoke(protocols.review, service(request, research_id).store, payload)


@router.get(PROJECT + "/provenance/{key}")
async def source_impact(research_id: str, request: Request, key: str, kind: str = Query("input", max_length=30),
                        version: str = Query("", max_length=128),
                        offset: int = Query(0, ge=0)):
    return await invoke(provenance.trace, service(request, research_id).store, key, kind=kind, offset=offset, version=version)


@router.post(PROJECT + "/provenance/reviews")
async def verify_source(research_id: str, request: Request, payload: provenance.VerifySource):
    return await invoke(provenance.verify, service(request, research_id).store, payload)


@router.post(PROJECT + "/provenance/citations")
async def cite_finding(research_id: str, request: Request, payload: provenance.CiteFinding):
    return await invoke(provenance.cite, service(request, research_id).store, payload)


@router.get(PROJECT + "/handoffs")
async def handoff_history(research_id: str, request: Request, cursor: int = Query(0,ge=0)):
    return await invoke(handoff.history, service(request,research_id).store, cursor=cursor)


@router.get(PROJECT + "/handoffs/{key}")
async def handoff_detail(research_id: str, key: str, request: Request):
    return await invoke(handoff.history, service(request,research_id).store, key)


@router.post(PROJECT + "/handoffs/preview")
async def preview_handoff(research_id: str, request: Request, payload: handoff.Choose):
    return await invoke(handoff.preview, service(request,research_id).store, payload)


@router.post(PROJECT + "/handoffs/{key}/withdraw")
async def withdraw_handoff(research_id: str, key: str, request: Request, payload: handoff.Withdraw):
    return await invoke(handoff.withdraw, service(request, research_id).store, key, payload)


@router.post(PROJECT + "/handoffs/download")
async def export_handoff(research_id: str, request: Request, payload: handoff.Export):
    from fastapi.responses import Response
    data = await invoke(handoff.download, service(request,research_id).store, payload)
    return Response(data, media_type="application/zip",headers={
        "Content-Disposition":'attachment; filename="review.researchpack.zip"', "Cache-Control":"no-store",
        "X-Content-Type-Options":"nosniff"})


@router.post(PROJECT + "/handoffs/inspect")
async def review_handoff(research_id: str, request: Request, payload: handoff.Inspect):
    return await invoke(handoff.inspect, service(request,research_id).store, payload)


@router.post(PROJECT + "/handoffs/import")
async def import_handoff(research_id: str, request: Request, payload: handoff.Import):
    return await invoke(handoff.store, service(request,research_id).store, payload)


@router.get(PROJECT + "/methods/reproduction")
async def reproduction(research_id: str, request: Request, experiment_id: str = Query(..., min_length=1,max_length=200)):
    from . import research_reproduction
    return await invoke(research_reproduction.inspect, service(request,research_id).store, experiment_id)


@router.get(PROJECT + "/discoveries")
async def discoveries(research_id: str, request: Request, question_id: str = Query(...,min_length=1,max_length=200)):
    return await invoke(discovery.view,verified_store(request,research_id),question_id)


@router.get(PROJECT + "/discoveries/{finding_id}/original")
async def workspace_original(research_id: str, finding_id: str, request: Request):
    return await invoke(discovery.workspace_original, verified_store(request, research_id), finding_id)


@router.patch(PROJECT + "/discoveries/subscription")
async def subscribe(research_id: str, request: Request, payload: discovery.Subscription):
    return await invoke(discovery.subscribe,verified_store(request,research_id),payload)


@router.post(PROJECT + "/discoveries/check")
async def check_sources(research_id: str, request: Request, payload: discovery.Check):
    return await invoke(discovery.check,verified_store(request,research_id),payload)


@router.post(PROJECT + "/discoveries/actions")
async def choose_lead(research_id: str, request: Request, payload: discovery.Choose):
    return await invoke(discovery.choose,verified_store(request,research_id),payload)


@router.get(PROJECT + "/method-reviews")
async def method_review_detail(research_id: str, request: Request, question_id: str = Query(...,min_length=1,max_length=200)):
    return await invoke(method_reviews.view,service(request,research_id).store,question_id)


@router.post(PROJECT + "/method-reviews")
async def check_method(research_id: str, request: Request, payload: method_reviews.Review):
    return await invoke(method_reviews.run,service(request,research_id).store,payload)
