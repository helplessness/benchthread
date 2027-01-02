from typing import Literal
import asyncio
import time
import uuid
from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from ..session.manager import SessionManager
from .workspace_scope import _workspace_context_from_request, _session_owner_kwargs
from .state import ServerState
from .goal_mode import (ACTIVE, public_goal, change_goal, goal_service, flush_goal_guidance, settle_data_wait,
                        record_goal_guidance, goal_budget_clock, goal_completion_verified, goal_display_status,
                        goal_for_client, goal_message_verifications, goal_reply_completion)
from .goal_jobs import received_goal_results, remember_goal_messages, unresolved_claims
from . import goal_research
from ..research.batches import BatchInput, review_batches
from ..research.models import canonical_json, sha256_text

router = APIRouter()


GoalDesktopPermission = Literal['ask', 'auto', 'review', 'full']


class GoalFile(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=2048)
    name: str = Field(default='', max_length=300)


class GoalSources(BaseModel):
    model_config = ConfigDict(extra='forbid')
    desktop_permission_mode: GoalDesktopPermission | None = None
    workspace_id: str = Field(min_length=1, max_length=128)
    research_context: dict | None = None
    wiki_context: dict | None = None
    round_ref: dict | None = None
    file_refs: list[GoalFile] = Field(default_factory=list, max_length=50)
    experiment_id: str = Field(default='', max_length=160)


class GoalStart(GoalSources):
    reasoning_effort: Literal["minimal", "low", "medium", "high"] = "medium"
    objective: str = Field(min_length=1, max_length=4000)
    criteria: str = Field(default='完成用户研究目标中的要求，结论必须有可核验证据；不明确时先询问用户，不得虚构实验结果。', min_length=1, max_length=4000)
    from_chat: bool = False
    improvement_mode: Literal['off', 'local', 'model'] = 'off'
    max_rounds: int = Field(default=8, ge=1, le=100)
    max_minutes: int = Field(default=30, ge=1, le=1440)
    steps_per_round: int = Field(default=12, ge=1, le=50)
    auto_approve_reviews: bool = False
    max_auto_computations: int = Field(default=3, ge=1, le=100)


class GoalAction(GoalSources):
    goal_id: str = Field(min_length=1, max_length=100)
    action: Literal['pause', 'resume', 'stop', 'guide', 'answer', 'review_policy', 'edit',
                    'wait_data', 'add_batch', 'reuse_baseline', 'bind_experiment', 'save_experiment']
    prior_goal_id: str = Field(default='', max_length=100)
    prior_batch_id: str = Field(default='', max_length=150)
    batch: BatchInput | None = None
    continue_after_save: bool = False
    data_due_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    revision: int | None = Field(default=None, ge=1)
    objective: str = Field(default='', max_length=4000)
    criteria: str = Field(default='', max_length=4000)
    auto_approve_reviews: bool = False
    max_auto_computations: int = Field(default=3, ge=1, le=100)
    question_id: str = Field(default='', max_length=100)
    answers: dict[str, str] | None = None
    note: str = Field(default='', max_length=2000)
    extra_rounds: int = Field(default=0, ge=0, le=100)
    extra_minutes: int = Field(default=0, ge=0, le=1440)

    @model_validator(mode="after")
    def check_research_action(self):
        if (self.batch is not None or self.continue_after_save) and self.action != 'add_batch':
            raise ValueError('只有记录新批次时才能附上读数或保存并继续')
        if self.data_due_at is not None and self.action != 'wait_data':
            raise ValueError('只有等待数据时才能设置预期到达时间')
        if (self.prior_goal_id or self.prior_batch_id) and self.action != 'reuse_baseline':
            raise ValueError('请通过沿用基线操作引用历史数据')
        if self.experiment_id and self.action != 'bind_experiment':
            raise ValueError('请通过关联实验操作选择实验')
        if self.action != 'guide' and (self.file_refs or self.round_ref is not None
                                       or self.wiki_context is not None or self.research_context is not None):
            raise ValueError('请通过补充指导添加资料')
        return self


async def scoped_session(request, session_id, workspace, *, native=False):
    context = _workspace_context_from_request(request, workspace_id=workspace)
    scope = _session_owner_kwargs(context, include_workspace=True)
    session = await SessionManager.get(session_id, **scope)
    if not session or SessionManager.is_archived_session(session):
        raise HTTPException(404, '会话不存在、已归档或无法访问')
    metadata = session.metadata or {}
    if native:
        from .desktop_inference import require_local_model
        await require_local_model(session)
    if native and (metadata.get('harness') or {}).get('runtime_id', 'tcode-native') != 'tcode-native':
        raise HTTPException(409, '目标模式目前仅支持 BenchThread 原生 Agent，请先切换到原生模式')
    return session, scope


def goal_response(session, goal, *, known_batches=''):
    # Observation belongs to every response, never to persisted goal metadata.
    if goal:
        from .goal_jobs import job_snapshot
        runtime = job_snapshot(session, goal)
        source = goal
        goal = goal_for_client(source)
        if goal['status'] == 'paused':
            goal['received_result_identifier'] = next(reversed(tuple(received_goal_results(session, source))), None)
        if goal['status'] == 'completed':
            goal['completion_verified'] = goal_completion_verified(goal)
        validation = goal.get('validation')
        if isinstance(validation, dict):
            if validation.get('validator') == 'disabled':
                goal['validation'] = dict(validation, verdict='skipped', goal_status='UNVERIFIED')
            elif goal['status'] not in {'completed', 'stopped'}:
                from ..guard.verification_display import verification_findings
                goal['verification_gaps'] = list(dict.fromkeys(
                    item['reason'] for item in verification_findings(validation)
                ))
        goal['external_runtime'] = runtime
        goal['display_status'] = goal_display_status(source)
        goal['message_count'] = len(getattr(session, 'messages', None) or [])
        goal['session_title'] = getattr(session, 'title', '') or ''
        if goal.get('batches'):
            # This ledger is append-only, including corrections. An idle
            # heartbeat need not transfer a potential 200,000 readings.
            signature = [goal["id"], [(b["id"], b.get("recorded_at")) for b in goal["batches"]]]
            goal["batch_revision"] = sha256_text(canonical_json(signature))
            if known_batches == goal["batch_revision"]:
                goal.pop("batches")
                goal["batches_unchanged"] = True
            else:
                goal['batches'] = review_batches(goal['batches'])
        goal['research_id'] = (session.metadata or {}).get('research_id') or ''
        history = (session.metadata or {}).get('goal_notebooks') or {}
        if history:
            goal['history'] = [dict(goal_id=key, objective=item['objective'][:100], status=item['status'],
                                    count=len(item['batches']), saved_at=item['saved_at'])
                               for key, item in history.items() if item.get('session_id') == session.id]
    return {'goal': goal}


@router.get('/api/sessions/{session_id}/goal')
async def get_goal(session_id: str, request: Request, workspace_id: str = Query(...),
                   known_batches: str = Query(default='', max_length=100)):
    session, _ = await scoped_session(request, session_id, workspace_id)
    return goal_response(session, public_goal(session, copy_batches=False), known_batches=known_batches)


@router.get('/api/sessions/{session_id}/goal/history/{goal_id}')
async def get_goal_notebook(session_id: str, goal_id: str, request: Request, workspace_id: str = Query(...)):
    session, _ = await scoped_session(request, session_id, workspace_id)
    record = ((session.metadata or {}).get('goal_notebooks') or {}).get(goal_id)
    if not record or record.get('session_id') != session.id:
        raise HTTPException(404, '找不到此会话的历史目标')
    return {'record': record}


@router.get('/api/sessions/{session_id}/goal/{goal_id}/batches/{batch_id}/original')
async def download_table(session_id: str, goal_id: str, batch_id: str, request: Request, workspace_id: str = Query(...)):
    from ..research.versions import table_archive, version_response
    session, _ = await scoped_session(request, session_id, workspace_id)
    record = public_goal(session)
    if not record or record['id'] != goal_id:
        record = ((session.metadata or {}).get('goal_notebooks') or {}).get(goal_id)
        if not record or record.get('session_id') != session.id:
            raise HTTPException(404, '未找到本会话的目标记录')
    batch = next((row for row in record.get('batches', []) if row['id'] == batch_id), None)
    if not batch or not batch.get('table_goal_id') or not batch.get('sha256'):
        raise HTTPException(404, '本批没有可取回的原始表格')
    archive = table_archive(session.workdir, batch['table_goal_id'])
    return await asyncio.to_thread(version_response, archive, dict(
        relative_path=batch['filename'], sha256=batch['sha256'], archived=True))


@router.post('/api/sessions/{session_id}/goal')
async def start_goal(session_id: str, body: GoalStart, request: Request):
    from ._shared import _delegated_session_lock
    async with _delegated_session_lock(f'goal-control:{session_id}'):
        if request.headers.get("x-tcode-draft-context"):
            return await _submit_editor_goal(session_id, body, request, _create_goal, body.objective)
        return await _create_goal(session_id, body, request)


async def _submit_editor_goal(session_id, body, request, run, message):
    from .desktop_drafts import claim_aux, accept_aux
    session, _ = await scoped_session(request, session_id, body.workspace_id, native=True)
    ticket = await asyncio.to_thread(claim_aux, request, session, "goal", message)
    result = await run(session_id, body, request)
    goal = result["goal"]
    await asyncio.to_thread(accept_aux, request, session, ticket, goal["id"], goal.get("revision") or 1)
    return result


async def _create_goal(session_id, body, request):
    session, scope = await scoped_session(request, session_id, body.workspace_id, native=True)
    from ._shared import _is_chat_session_busy
    if ServerState.is_running(session_id) or _is_chat_session_busy(session_id):
        raise HTTPException(409, '请等待当前运行结束后开启目标模式')
    if not body.objective.strip() or not body.criteria.strip():
        raise HTTPException(422, '请填写目标和完成条件')
    selected = await goal_research.resolve_selection(session, body, request)
    if body.experiment_id:
        selected['experiment'] = await _checked_experiment(session, body.experiment_id)
        if selected.get('research_round') and selected['research_round']['experiment_id'] != body.experiment_id:
            raise HTTPException(409, '所选运行与目标实验不一致')
    now = time.time()
    goal = dict(schema='tcode.goal-mode.v1', id='goal-' + uuid.uuid4().hex, objective=body.objective.strip(), criteria=body.criteria.strip(),
                max_rounds=body.max_rounds, steps_per_round=body.steps_per_round, rounds_used=0,
                reasoning_effort=body.reasoning_effort,
                deadline=now + body.max_minutes * 60, created_at=now, updated_at=now,
                status='ready', progress='', next_step='', reason='', run_ids=[], auto_approved_review_ids=[],
                auto_approve_reviews=body.auto_approve_reviews, max_auto_computations=body.max_auto_computations)
    from .goal_improvement import initial_mode, optional
    requested = body.improvement_mode if 'improvement_mode' in body.model_fields_set else None
    if requested not in (None, 'off'):
        goal.update(await initial_mode(session, requested))
    elif requested is None:
        goal.update(await optional(initial_mode, session, None) or {})
    if body.desktop_permission_mode is not None:
        goal['desktop_permission_mode'] = body.desktop_permission_mode
    previous = public_goal(session)
    jobs = None
    if previous and previous['status'] in {'completed', 'stopped'} and (
            previous.get('batches') or previous.get('files') or previous.get('experiment')):
        jobs = await asyncio.to_thread(goal_research.job_snapshot, session, previous)

    def mutate(current):
        existing = public_goal(current)
        if existing and existing['status'] not in {'completed', 'stopped'}:
            raise HTTPException(409, '当前会话已有未结束目标，请继续或停止它')
        if jobs is not None and existing and existing['id'] == previous['id']:
            from ..research.models import utc_now_iso
            record = goal_research.notebook_record(current, existing, jobs)
            current.metadata.setdefault('goal_notebooks', {})[existing['id']] = dict(record, saved_at=utc_now_iso())
        if existing:
            verdicts = goal_message_verifications(current, current.messages)
            remember_goal_messages(current, existing, completion=goal_reply_completion(existing, verdicts))
            current.metadata['answered_goal_question_calls'] = list(set(current.metadata.get('answered_goal_question_calls') or []) | set(existing.get('answered_question_calls') or []))
        if existing and existing['status'] == 'stopped':
            current.metadata['stopped_goal_run_ids'] = list(dict.fromkeys([
                *current.metadata.get('stopped_goal_run_ids', []), *existing.get('run_ids', []),
            ]))
        current.metadata = {**(current.metadata or {})}
        goal_research.attach_selection(current, goal, selected)
        current.metadata['goal_mode'] = goal
        if body.from_chat:
            from ..types import Message
            if not current.messages and (getattr(current, 'title', '') or '').strip() in ('', 'New Chat', '新会话', '新任务'):
                first = goal['objective'].splitlines()[0].strip()
                current.title = '研究目标' if first.startswith('### ') else first[:56]
            current.messages.append(Message(role='user', content=goal['objective'], id='msg-' + uuid.uuid4().hex,
                                           metadata={'goal_id': goal['id'], 'purpose': 'goal_request'}))
        return goal
    created = await SessionManager.mutate(session_id, mutate, **scope)
    goal_research.schedule_index(session, selected)
    await goal_service.start()
    goal_service.wake(session_id, created['id'], 'created')
    return goal_response(session, created)


async def _checked_experiment(session, experiment_id):
    try:
        return await asyncio.to_thread(goal_research.resolve_experiment, session, experiment_id, verify=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(409, '当前课题中找不到所选实验，请重新选择') from exc


class GoalBatchPreview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    workspace_id: str = Field(min_length=1, max_length=128)
    goal_id: str = Field(min_length=1, max_length=100)
    batch: BatchInput


@router.post('/api/sessions/{session_id}/goal/batch-preview')
async def preview_batch(session_id: str, body: GoalBatchPreview, request: Request):
    session, _ = await scoped_session(request, session_id, body.workspace_id, native=True)
    goal = public_goal(session)
    if not goal or goal['id'] != body.goal_id or goal['status'] in {'completed', 'stopped'}:
        raise HTTPException(409, '目标已变化，请重新打开目标详情')
    try:
        item, _ = await asyncio.to_thread(goal_research.observation, session, goal, body.batch)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {'batch': item}


async def _add_batch(session, scope, goal, body):
    from ._shared import _is_chat_session_busy
    from ..research.versions import save_table

    if body.action == 'add_batch' and not body.batch:
        raise HTTPException(422, '请提供本批记录')
    try:
        if body.action == 'reuse_baseline':
            item = await asyncio.to_thread(goal_research.historical_baseline, session, body.prior_goal_id, body.prior_batch_id)
            raw = b''
        else:
            item, raw = await asyncio.to_thread(goal_research.observation, session, goal, body.batch)
        existing = next((b for b in goal.get('batches', []) if b['id'] == item['id']), None)
        if existing:
            if any(existing.get(k) != v for k, v in item.items()):
                raise ValueError('本批已保存，不能覆盖，请另建批次')
            if item.get("supersedes_id"):
                from ..research.decision_materials import goal_corrected
                await asyncio.to_thread(goal_corrected, session, goal["id"], item)
            return goal_response(session, goal)
        if goal['status'] in {'completed', 'stopped'}:
            raise HTTPException(409, '目标已经结束，请创建新目标')
        if len(goal.get('batches', [])) >= 200:
            raise ValueError('本目标已有 200 批数据，请将记录保存到实验并新建目标')
        if body.continue_after_save and (goal['status'] != 'waiting_data' or item['issues']):
            raise ValueError('请先单独保存记录，核对等待状态及比较条件后再继续')
        if raw:
            item['relative_path'] = await asyncio.to_thread(save_table, session.workdir, goal['id'], item['filename'], raw)
            item['table_goal_id'] = goal['id']
    except (OSError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc

    def add(current):
        latest = public_goal(current)
        if not latest or latest['id'] != goal['id'] or latest['status'] in {'completed', 'stopped'}:
            raise HTTPException(409, '目标已结束或被替换，未保存此批数据')
        saved = next((b for b in latest.get('batches', []) if b['id'] == item['id']), None)
        if saved:
            if any(saved.get(k) != v for k, v in item.items()):
                raise HTTPException(409, '同一批次号已保存其他内容，请核对后更正')
            return latest
        if len(latest.get('batches', [])) >= 200:
            raise HTTPException(409, '当前目标批次已满')
        if latest.get('batches', []) != goal.get('batches', []):
            raise HTTPException(409, '批次或基线已变化，请刷新后核对')
        running = latest['status'] == 'running'
        if not running and (ServerState.is_running(current.id) or _is_chat_session_busy(current.id)):
            raise HTTPException(409, '请等待当前对话结束，再保存本批记录')
        now = time.time()
        item.update(recorded_at=now, revision=latest.get('revision', 1))
        latest.setdefault('batches', []).append(item)
        if body.continue_after_save and latest['status'] == 'waiting_data':
            settle_data_wait(latest, now)
            if now >= latest['deadline'] or latest['rounds_used'] >= latest['max_rounds']:
                latest.update(status='budget_exhausted', reason='本批数据已保存，增加预算后再分析')
            elif any(q['status'] == 'pending' for q in latest.get('questions', [])):
                latest.update(status='needs_input', waiting_questions=True, reason='本批数据已保存，请回答剩余问题')
            else:
                latest.update(status='ready', reason='本批数据已保存，准备继续分析')
            if body.desktop_permission_mode is not None:
                latest['desktop_permission_mode'] = body.desktop_permission_mode
        latest['updated_at'] = now
        record_goal_guidance(current, latest, '已记录实验数据：' + goal_research.batch_summary(item)
                             + '。请按原目标分析，不代表批准新的计算。', acknowledge_questions=False)
        return latest

    result = await SessionManager.mutate(session.id, add, **scope)
    if item.get("supersedes_id"):
        from ..research.decision_materials import goal_corrected
        await asyncio.to_thread(goal_corrected, session, goal["id"], item)
    if result['status'] in ACTIVE:
        await goal_service.start()
        goal_service.wake(session.id, goal['id'], 'batch:' + item['id'])
    return goal_response(session, result)


@router.post('/api/sessions/{session_id}/goal/action')
async def goal_action(session_id: str, body: GoalAction, request: Request):
    from ._shared import _delegated_session_lock
    async with _delegated_session_lock(f'goal-control:{session_id}'):
        if body.action == "guide" and request.headers.get("x-tcode-draft-context"):
            return await _submit_editor_goal(session_id, body, request, _apply_goal_action, body.note)
        return await _apply_goal_action(session_id, body, request)


async def _apply_goal_action(session_id, body, request):
    session, scope = await scoped_session(request, session_id, body.workspace_id, native=body.action not in {'pause', 'stop', 'review_policy'})
    goal = public_goal(session)
    if not goal or goal['id'] != body.goal_id:
        raise HTTPException(409, '目标状态已变化，请刷新后重试')
    if (body.action == 'resume' or body.continue_after_save) and unresolved_claims(goal):
        raise HTTPException(409, '提交结果待核对，请先查看原作业。系统不会重复提交。')
    if body.action == 'save_experiment':
        try:
            await asyncio.to_thread(goal_research.save_goal_snapshot, session, goal, body.note.strip())
        except (LookupError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return goal_response(session, goal)
    if body.action == 'bind_experiment':
        if goal['status'] == 'running':
            raise HTTPException(409, '本轮正在执行，请在本轮结束后关联实验')
        ref = await _checked_experiment(session, body.experiment_id) if body.experiment_id else None
        if goal.get('research_round') and (ref or {}).get('experiment_id') != goal['research_round']['experiment_id']:
            raise HTTPException(409, '目标已有明确的运行引用，不能改为其他实验')
        updated = await change_goal(session_id, scope, goal['id'], expected_updated_at=goal['updated_at'], experiment=ref)
        if not updated:
            raise HTTPException(409, '目标状态已变化，请刷新后重试')
        return goal_response(session, updated)
    if body.action in {'add_batch', 'reuse_baseline'}:
        return await _add_batch(session, scope, goal, body)
    if goal['status'] == 'stopped' or (goal['status'] == 'completed' and body.action != 'answer'):
        raise HTTPException(409, '目标已经结束，请创建新目标')
    if body.action == 'wait_data':
        if not body.note.strip():
            raise HTTPException(422, '请填写在等哪批实验数据')
        if body.data_due_at is not None and body.data_due_at <= time.time():
            raise HTTPException(422, '预期到达时间需要晚于现在')
        if (goal['status'] not in {'needs_input', 'blocked', 'ready', 'paused', 'waiting_data', 'waiting_external'}
                or goal.get('review_wait_started_at') is not None or ServerState.is_running(session_id)):
            raise HTTPException(409, '请先等待本轮结束或处理审核，再设置等待数据')
        result = await change_goal(session_id, scope, goal['id'], expected_updated_at=goal['updated_at'],
                                   status='waiting_data', data_request=body.note.strip(), data_due_at=body.data_due_at,
                                   reason='已保留当前进度，数据到齐后请确认继续')
        if not result:
            raise HTTPException(409, '目标状态已变化，请刷新后重试')
        return goal_response(session, result)
    if body.action == 'edit':
        objective, criteria = body.objective.strip(), body.criteria.strip()
        if not objective or not criteria or body.revision is None:
            raise HTTPException(422, '请填写研究目标和完成条件，并从目标详情保存')

        def edit(current):
            latest = public_goal(current)
            if (not latest or latest['id'] != body.goal_id or latest['status'] in {'completed', 'stopped'}
                    or latest.get('revision', 1) != body.revision):
                raise HTTPException(409, '目标已结束或被修改，请重新打开编辑后核对')
            if (latest['objective'], latest['criteria']) == (objective, criteria):
                return latest
            prior = {k: latest[k] for k in ('objective', 'criteria', 'progress', 'next_step', 'validation',
                                            'validation_message_id') if k in latest}
            latest.setdefault('edit_history', []).append(dict(prior, revision=body.revision, edited_at=time.time()))
            for key in ('validation', 'validation_message_id', 'stage_message_id', 'pending_text_repair', 'pending_source_followup', 'source_route_claims',
                        'progress_observations', 'no_progress_rounds'):
                latest.pop(key, None)
            latest.update(objective=objective, criteria=criteria, revision=body.revision + 1,
                          updated_at=time.time(), next_step='', progress='')
            current.metadata['goal_mode'] = latest
            return latest

        # Editing isn't a resume, approval, or new submission. The existing
        # supervisor picks up the revision on its next eligible round.
        return goal_response(session, await SessionManager.mutate(session_id, edit, **scope))
    if body.action == 'review_policy':
        result = await change_goal(session_id, scope, goal['id'],
                                  auto_approve_reviews=body.auto_approve_reviews,
                                  max_auto_computations=body.max_auto_computations)
        if result and result['status'] in ACTIVE | {'needs_input'}:
            goal_service.wake(session_id, goal['id'])
        return goal_response(session, result)
    if body.action == 'answer':
        from ._shared import _is_chat_session_busy
        from .goal_questions import parse_answer, resume_after_questions
        if body.answers is None and (not body.question_id or not body.note.strip()):
            raise HTTPException(422, '请选择问题并填写回答')
        live = goal_service.tasks.get(session_id)
        owned_running = live and not live.done() and goal['status'] == 'running'
        if (ServerState.is_running(session_id) or _is_chat_session_busy(session_id)) and not owned_running:
            raise HTTPException(409, '请等待当前普通聊天结束后补答，未修改回答')
        def answer(current):
            latest = public_goal(current)
            if not latest or latest['id'] != body.goal_id or latest['status'] == 'stopped':
                raise HTTPException(409, '目标已变化，请刷新后重试')
            answers = body.answers if body.answers is not None else {body.question_id: body.note.strip()}
            questions = {q['id']: q for q in latest.get('questions', [])}
            if not answers or not set(answers).issubset(questions):
                raise HTTPException(404, '问题不存在或不属于当前目标')
            required = {q['id'] for q in questions.values() if q['status'] == 'pending' and q['required']}
            if not required.issubset(answers):
                raise HTTPException(422, '请完成当前问题组的全部必填题，再统一提交')
            parsed = []
            for question_id, raw in answers.items():
                question = questions[question_id]
                if not raw.strip() and not question['required']:
                    if question['status'] == 'pending':
                        parsed.append((question, '', {'type':'custom', 'answer':''}, ''))
                    continue
                try:
                    value, details = parse_answer(question, raw.strip())
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
                if question['status'] == 'answered':
                    if question['answer'] != value and question.get('raw_answer', question['answer']) != raw.strip():
                        raise HTTPException(409, '此问题已回答，请通过聊天补充新的指导')
                    continue
                parsed.append((question, value, details, raw.strip()))
            if not parsed:
                return latest
            # All answers are validated before the first persisted change.
            for question, value, details, raw in parsed:
                question.update(status='answered', answer=value, raw_answer=raw,
                                answer_details=details, answered_at=time.time())
            if body.desktop_permission_mode is not None:
                latest['desktop_permission_mode'] = body.desktop_permission_mode
            resume_after_questions(latest, session_id, allow_completed=True)
            if latest['status'] == 'needs_input':
                if latest['deadline'] <= goal_budget_clock(latest) or latest['rounds_used'] >= latest['max_rounds']:
                    latest['reason'] = '回答已保存；轮次或时间预算已耗尽，请增加预算后继续'
                elif latest.get('waiting_questions') and any(q['status'] == 'pending' for q in latest.get('questions', [])):
                    latest['reason'] = '回答已保存；仍有未回答的问题，全部回答后继续'
            latest['updated_at'] = time.time()
            guidance = '\n'.join(f"用户补答：{q['payload']['question']}\n回答：{value}" for q, value, _, _ in parsed)
            record_goal_guidance(current, latest, guidance + '\n仅调整后续工作，不自动重跑计算；此回答不是工具授权。', acknowledge_questions=False)
            return latest
        result = await SessionManager.mutate(session_id, answer, **scope)
        await goal_service.start()
    elif body.action == 'guide':
        from ._shared import _is_chat_session_busy
        if not body.note.strip():
            raise HTTPException(422, '请填写补充指导')
        live = goal_service.tasks.get(session_id)
        if (ServerState.is_running(session_id) or _is_chat_session_busy(session_id)) and not (live and not live.done() and goal['status'] == 'running'):
            raise HTTPException(409, '请等待当前普通聊天结束后补充目标指导')
        if goal['status'] != 'waiting_data' and (goal['deadline'] <= goal_budget_clock(goal) or goal['rounds_used'] >= goal['max_rounds']):
            raise HTTPException(409, '预算已耗尽，请明确增加预算后继续；补充指导不会自动增加预算')
        selected = await goal_research.resolve_selection(session, body, request)
        def guide(current):
            latest = public_goal(current)
            if not latest or latest['id'] != body.goal_id or latest['status'] in {'completed', 'stopped'}:
                raise HTTPException(409, '目标状态已变化，请刷新后重试')
            if selected.get('experiment') and latest.get('experiment') and selected['experiment']['experiment_id'] != latest['experiment']['experiment_id']:
                raise HTTPException(409, '所选运行不属于当前目标关联的实验')
            goal_research.attach_selection(current, latest, selected)
            if (latest['status'] in {'needs_input', 'blocked'} and latest.get('review_wait_started_at') is None
                    and not unresolved_claims(latest)):
                latest.update(status='ready', reason='')
            latest['updated_at'] = time.time()
            record_goal_guidance(current, latest, body.note.strip(), acknowledge_questions=latest['status'] != 'waiting_data')
            if body.desktop_permission_mode is not None:
                latest['desktop_permission_mode'] = body.desktop_permission_mode
            return latest
        result = await SessionManager.mutate(session_id, guide, **scope)
        goal_research.schedule_index(session, selected)
        await goal_service.start()
    elif body.action in {'pause', 'stop'}:
        state = 'paused' if body.action == 'pause' else 'stopped'
        await change_goal(session_id, scope, goal['id'], status=state, reason='用户暂停' if state == 'paused' else '用户停止')
        await goal_service.cancel_round(session_id)
        await SessionManager.mutate(session_id, flush_goal_guidance, **scope)
        result = await change_goal(session_id, scope, goal['id'], status=state)
    else:
        from ._shared import _is_chat_session_busy
        if ServerState.is_running(session_id) or _is_chat_session_busy(session_id):
            raise HTTPException(409, '请等待当前普通聊天运行结束后继续目标')
        if goal['status'] in ACTIVE and goal['status'] != 'recovering':
            raise HTTPException(409, '目标仍在运行或等待已有计算，不需要重复继续')
        if goal.get('review_wait_started_at') is not None:
            raise HTTPException(409, '目标在等待人工审核，请先处理审核；不需要手动继续')
        # The request bounds each explicit grant. Never discard part of it.
        rounds = goal['max_rounds'] + body.extra_rounds
        now = time.time()
        settle_data_wait(goal, now)
        deadline = max(now, goal['deadline']) + body.extra_minutes * 60 if body.extra_minutes else goal['deadline']
        missing = [name for name, exhausted in (('轮次', rounds <= goal['rounds_used']),
                                                ('时间', deadline <= time.time())) if exhausted]
        if missing:
            raise HTTPException(409, f"预算已耗尽，请增加{'和'.join(missing)}后再继续")
        result = await change_goal(session_id, scope, goal['id'], expected_updated_at=goal['updated_at'],
                                   status='ready', reason='', max_rounds=rounds,
                                   deadline=deadline, guidance_note=body.note.strip(),
                                   **({'desktop_permission_mode': body.desktop_permission_mode} if body.desktop_permission_mode is not None else {}))
        if not result:
            raise HTTPException(409, '目标状态已变化，请核对剩余预算后继续')
        await goal_service.start()
    if result and result['status'] in ACTIVE:
        event_id = (f"guidance:{result.get('guidance_version', 0)}" if body.action in {'guide', 'answer'}
                    else f"{body.action}:{result['updated_at']}")
        goal_service.wake(session_id, goal['id'], event_id)
    return goal_response(session, result)
