"""Unified, owner-scoped recall; search snippets are not verified source reads."""
from __future__ import annotations

import base64
import json
from functools import wraps

from .. import desktop_scope
from ..evidence.store import EvidenceStore, local_evidence_reads
from ..runtime.platform_knowledge.contracts import KnowledgeOwner, PlatformKnowledgeValidationError
from ..runtime.platform_knowledge.wiki_service import WikiService
from .experience_store import ResearchExperienceStore
from .hypothesis_map import HypothesisMap
from .models import canonical_json, sha256_text
from .read_service import ResearchReadService, _terms
from .topic_store import ResearchTopicStore


def rank_weight(rank, weight=1.0):
    """Shared reciprocal-rank score. No read, scope expansion or projection pinning."""
    return weight / (60 + rank)


def _read_scope(f):
    @wraps(f)
    def guarded(self, *args, **kwargs):
        if not self.local_search_only:
            return f(self, *args, **kwargs)
        with local_evidence_reads(self.owner["workdir"]):
            return f(self, *args, **kwargs)
    return guarded


class KnowledgeSearch:
    _inactive = {'archived', 'retracted', 'withdrawn', 'superseded', 'removed', 'missing', 'stale', 'disabled', 'invalid', 'deleted'}

    def __init__(self, *, wiki_allowed=True, personal_notes=False, local_search_only=False, **owner):
        self.local_search_only = local_search_only
        self.personal_notes = personal_notes and not local_search_only
        self.owner = {k: str(owner.get(k) or '') for k in ('tenant_id', 'user_id', 'workspace_id', 'workdir')}
        identity = KnowledgeOwner(**self.owner)
        self.wiki = WikiService(identity, local_search_only=local_search_only) if wiki_allowed else None
        self.reader = ResearchReadService(**self.owner)
        self.map = HypothesisMap(**self.owner)
        self.scope = sha256_text(canonical_json(desktop_scope.logical_owner(self.owner)))

    def _verify_scope(self):
        if self.scope != sha256_text(canonical_json(desktop_scope.logical_owner(self.owner))):
            raise ValueError("工作区已变更，请重新打开")

    def _history(self, reference, data=None):
        """A pinned source projection is never an independent grant to read it."""
        from pathlib import Path
        from ..maintenance.paths import read_json, write_json, digest
        path = desktop_scope.checked(Path(self.owner["workdir"]) / ".tcode/knowledge-revisions"
                                     / (sha256_text(reference) + ".json"))
        if data is not None and not path.exists():
            path.parent.mkdir(mode=0o700, exist_ok=True)
            write_json(path, {"ref": reference, "projection": data, "digest": digest(data)})
        value = read_json(path)
        desktop_scope.require(value.get("ref") == reference and digest(value["projection"]) == value["digest"])
        return value["projection"]

    def _reference(self, kind, identifier, project, digest, *, pin=None):
        data = [self.scope, kind, identifier, project, digest]
        ref = base64.urlsafe_b64encode(canonical_json(data).encode()).decode().rstrip('=')
        if not self.local_search_only and desktop_scope.managed() and pin is not None:
            self._verify_scope()
            self._history(ref, pin)
        return ref

    def _source(self, kind, identifier, project='', *, cache=None):
        cache = {} if cache is None else cache
        key = (kind, identifier, project)
        if key in cache:
            return cache[key]
        if kind == 'wiki':
            if self.wiki is None:
                raise LookupError('知识来源不存在或不可访问')
            try:
                page = self.wiki.read(identifier)
            except Exception as exc:
                if isinstance(exc, PlatformKnowledgeValidationError) or type(exc).__name__ == 'WikiNotFoundError':
                    raise LookupError('知识来源不存在或不可访问') from None
                raise
            claims = page.get('claims') or []
            data = {'title': page.get('title'), 'content': page.get('content') or page.get('summary') or '',
                    'status': page.get('status'), 'source_revision': page.get('revision'), 'evidence_ids': list(dict.fromkeys(
                        str(e) for c in claims for e in c.get('evidence_ids', []))), 'kind': '知识页面',
                    'claim_states': [{k: c.get(k) for k in ('statement', 'status', 'support_status')} for c in claims[:30]]}
        elif kind == 'evidence':
            data = self.map.source('evidence', identifier)
            if data['status'] == 'missing' and not data.get('content'):
                raise LookupError('来源缺失或原文校验未通过')
            data = {**data, 'kind': data.get('source_label') or '来源证据', 'evidence_ids': []}
        elif kind == 'retry' and not self.local_search_only:
            from .review_recall import citation
            data = citation(self.owner, project, identifier)
        elif kind == 'handoff':
            from .handoff import citation
            data = citation(self.owner, project, identifier)
        elif kind in {'finding', 'episode', 'experience'}:
            if kind == 'experience' and not project:
                if not self.personal_notes or not identifier:
                    raise LookupError('个人经验不可用')
                notes = ResearchExperienceStore.list_items(**self.owner, unassigned_only=True,
                                                           personal_id=identifier, limit=1)
                if not notes:
                    raise LookupError('个人经验不可用')
                item = notes[0].to_dict()
            else:
                item = self.reader.get_object(project, kind, identifier)['item']
            def readable(value):
                if isinstance(value, dict):
                    return '\n'.join(readable(v) for k, v in value.items() if not k.endswith('_id') and not k.endswith('_ids'))
                if isinstance(value, list):
                    return '\n'.join('- ' + readable(v) for v in value)
                return str(value or '')
            content = '\n\n'.join('## ' + label + '\n' + readable(item[key]) for key, label in (
                ('statement', '记录的结论'), ('summary', '研究记录内容'), ('scope', '适用范围'),
                ('decisions', '已记录的决定'), ('failed_paths', '尝试过的路线'), ('findings', '阶段发现'))
                if item.get(key))
            data = {'title': item.get('title') or item.get('statement') or item.get('summary') or '研究记录',
                    'content': content, 'provenance': item.get('provenance'),
                    'status': item.get('status') or item.get('state') or 'active',
                    'evidence_ids': item.get('evidence_ids') or [], 'source_revision': item.get('revision'),
                    'kind': ('个人研究经验' if not project else '研究结论' if kind == 'finding' else '研究经历')}
        else:
            raise ValueError('未知来源类型')
        linked = list(dict.fromkeys(str(value) for value in data.get('evidence_ids', [])))
        supporting = []
        for evidence_id in linked[:8]:
            try:
                source = self._source('evidence', evidence_id, cache=cache)
            except LookupError:
                source = {'title': '关联依据不可用', 'status': 'missing', 'content_hash': '', 'content': ''}
            supporting.append({**source, 'usable': source.get('status') not in self._inactive,
                               'evidence_id': evidence_id})
        # Bind citations to linked-source state as well as the saved page body.
        digest = sha256_text(canonical_json({**data, 'supporting': [
            [s['evidence_id'], s['content_hash'], s['status']] for s in supporting]}))
        # A selective approval may publish only structured claims. Their text
        # is already in the digest; projecting it must not invalidate old links.
        content = str(data['content'])
        if kind == 'wiki' and not content.strip():
            content = '\n'.join(c['statement'] for c in data['claim_states'] if c.get('statement'))
        result = {**data, 'content': content[:20000], 'title': str(data.get('title') or '来源记录')[:300],
                  'content_hash': digest, 'content_truncated': data.get('content_truncated', False) or len(content) > 20000,
                  'supporting_sources': supporting, 'supporting_source_count': len(linked),
                  'supporting_sources_truncated': len(linked) > 8}
        cache[key] = result
        return result

    @_read_scope
    def read(self, reference):
        self._verify_scope()
        if not isinstance(reference, str) or len(reference) > 2400:
            raise ValueError('无效来源引用')
        try:
            scope, kind, identifier, project, expected = json.loads(base64.urlsafe_b64decode(reference + '=' * (-len(reference) % 4)))
            if scope != self.scope or not all(isinstance(v, str) for v in (kind, identifier, project, expected)):
                raise ValueError()
        except Exception:
            raise ValueError('来源引用与当前工作区不匹配') from None
        data = self._source(kind, identifier, project)
        changed = data['content_hash'] != expected
        if changed and self.local_search_only:
            raise LookupError("来源已变化，请重新核对")
        if desktop_scope.managed():
            if data.get("status") in self._inactive:
                raise LookupError("原件不可用")
            if changed and kind in {'handoff', 'retry'}:
                raise LookupError("历史来源已变化，请重新核对")
            if changed:
                pinned = self._history(reference)
                desktop_scope.require(pinned["content_hash"] == expected)
                for previous in pinned["supporting_sources"]:
                    current = self._source("evidence", previous["evidence_id"])
                    if current["status"] in self._inactive or current["content_hash"] != previous["content_hash"]:
                        raise LookupError("关联原件不可用")
                data = pinned
        supporting = [{**s, 'citation': '[knowledge:' + self._reference('evidence', s['evidence_id'], '', s['content_hash']) + ']'
                       if s['content_hash'] else ''} for s in data['supporting_sources']]
        checked_ok = all(s['usable'] for s in supporting)
        support_complete = not data['supporting_sources_truncated'] and checked_ok
        usable = kind not in {'handoff', 'retry'} and data.get('status') not in self._inactive and support_complete and not (desktop_scope.managed() and changed)
        state = ('withdrawn' if data.get('status') in {'retracted', 'withdrawn', 'removed', 'deleted'}
                 else 'missing' if data.get('status') == 'missing'
                 else 'historical' if not usable or changed else 'available')
        notice = '已读取当前保存来源；不等于科研验证。'
        if changed:
            notice += '引用对应的内容、版本或关联依据已变化，请核对当前内容后重新回答。'
        if changed and desktop_scope.managed():
            notice = "正在查看引用时的历史修订，当前版本已变化。"
        # A bounded check is not a stale version. Keep whole-page use disabled,
        # but distinguish it from a changed page or a failed source check.
        limited = (data['supporting_sources_truncated'] and checked_ok
                   and not changed and data.get('status') not in self._inactive)
        if data['supporting_sources_truncated']:
            notice += f"关联依据已检查 {len(supporting)}/{data['supporting_source_count']} 条。"
        if not checked_ok:
            notice += '部分关联依据已撤回、失效或缺失，请重新核对。'
        if limited:
            notice += '不能把整页作为已核实依据；可逐条核对并引用本次已读取的关联来源。'
        elif not usable:
            notice += '本记录仅可用于说明历史或当前状态，不能支持新的事实论断。'
        notice += data.get('source_notice', '')
        return {'source_checked': True, 'changed': changed, 'usable': usable, 'state': state,
                'support_check_limited': limited,
                'citation': '[knowledge:' + self._reference(kind, identifier, project, data['content_hash'], pin=None if kind in {'handoff', 'retry'} else data) + ']',
                **data, 'supporting_sources': supporting,
                'notice': notice}

    @_read_scope
    def search(self, question, alternatives=(), *, limit=8, project_offset=0, kinds=None, project_id=None):
        self._verify_scope()
        queries = list(dict.fromkeys(str(q).strip()[:500] for q in [question, *alternatives] if str(q).strip()))[:5]
        if not queries:
            raise ValueError('请输入检索问题')
        hits, warnings, source_cache = {}, [], {}
        modes = set()

        def add(kind, identifier, project, title, snippet, rank):
            key = (kind, identifier, project)
            weight = {'evidence': 1.5, 'wiki': 1.3, 'finding': 1.2, 'experience': 0.9, 'episode': 0.7, 'handoff': 0.65, 'retry': 0.8}[kind]
            if not identifier:
                return
            if key in hits:
                hits[key]['score'] += rank_weight(rank, weight)
                return
            try:
                data = self._source(kind, identifier, project, cache=source_cache)
            except (ValueError, LookupError, PlatformKnowledgeValidationError):
                return
            if data.get('status') in self._inactive:
                return
            hits[key] = {'title': data['title'], 'kind': data['kind'],
                         'snippet': data['content'][:800], 'status': data.get('status'),
                         'reference': self._reference(kind, identifier, project, data['content_hash'], pin=None if kind in {'handoff', 'retry'} else data),
                         'source_checked': False, 'score': rank_weight(rank, weight)}

        try:
            if kinds is not None and not set(kinds).difference({"evidence", "wiki"}):
                projects = []
            elif project_id:
                project = ResearchTopicStore.get_project(project_id, **self.owner)
                projects = [project] if project and project.status == "active" else []
            else:
                projects = ResearchTopicStore.list_projects(**self.owner, include_archived=not self.local_search_only, limit=51, offset=project_offset)
        except Exception:
            projects = []
            warnings.append('研究历史暂不可用，不能据此判断没有相关资料。')
        if not self.local_search_only and projects and (kinds is None or "retry" in kinds):
            from .review_recall import matches
            try:
                allowed = [p.research_id for p in projects[:50]]
                for rank, (project, note_id) in enumerate(matches(self.owner, allowed, queries, limit), 1):
                    add("retry", note_id, project, "", "", rank)
            except Exception:
                warnings.append("部分重试条件暂不可用，当前检索未覆盖这些记录。")
        for query in queries:
            try:
                wiki_results = [self.wiki.search(query, limit=limit)] if self.wiki is not None and (kinds is None or "wiki" in kinds) else []
                # Chinese FTS may keep a complete phrase as one token. Existing
                # LIKE fallback needs each rewritten term, not the whole term list.
                if wiki_results and not wiki_results[0].get('hits') and len(query.split()) > 1:
                    wiki_results.extend(self.wiki.search(term, limit=limit) for term in query.split()[:3] if len(term) >= 2)
                for wiki in wiki_results:
                    modes.add(str(wiki.get('search_mode') or '词项检索'))
                    for rank, item in enumerate(wiki.get('hits', []), 1):
                        add('wiki', item.get('page_id'), '', item.get('title'), item.get('summary'), rank)
            except PlatformKnowledgeValidationError:
                warnings.append('当前工作区暂无可用 Wiki。')
            except Exception:
                warnings.append('Wiki 检索暂不可用，不能据此判断没有相关资料。')
            try:
                available = not self.local_search_only or EvidenceStore.evidence_path(self.owner["workdir"]).is_file()
                records = EvidenceStore.search(query=query, workdir=self.owner['workdir'], limit=limit) if available and (kinds is None or "evidence" in kinds) else []
                for rank, item in enumerate(records, 1):
                    add('evidence', item.evidence_id, '', item.title, item.content, rank)
            except Exception:
                warnings.append('证据检索暂不可用，不能据此判断没有相关资料。')
            if self.personal_notes and not project_offset and kinds is None and not project_id:
                try:
                    terms = tuple(sorted(_terms(query), key=lambda t: (-len(t), t))) or (query,)
                    notes = ResearchExperienceStore.list_items(**self.owner, unassigned_only=True,
                                                               personal_terms=terms, limit=limit)
                    for rank, note in enumerate(notes, 1):
                        add('experience', note.experience_id, '', note.title, note.summary, rank)
                except Exception:
                    warnings.append('个人研究经验暂不可用，检索覆盖不完整。')
            for project in projects[:50]:
                from .handoff import search_copies
                try:
                    copies = search_copies(self.owner, project.research_id, query, limit) if kinds is None or "handoff" in kinds else ()
                    for rank, entry in enumerate(copies, 1):
                        add("handoff", entry["handoff_id"], project.research_id, entry["title"], "", rank)
                except (ValueError, LookupError, OSError):
                    warnings.append("有只读交接不可访问，当前结果未包含这部分记录。")
                for kind, method, id_key in (('finding', self.reader.list_findings, 'finding_id'),
                        ('episode', self.reader.list_episodes, 'episode_id'),
                        ('experience', self.reader.list_experience, 'experience_id')):
                    if kinds is not None and kind not in kinds:
                        continue
                    try:
                        result = method(project.research_id, query=query, limit=limit)
                    except Exception:
                        warnings.append('部分研究记录暂不可用，检索覆盖不完整。')
                        continue
                    for rank, item in enumerate(result['items'], 1):
                        add(kind, item.get(id_key), project.research_id,
                            item.get('title') or item.get('statement') or project.title,
                            item.get('statement') or item.get('summary') or item.get('content'), rank)
        ordered = sorted(hits.items(), key=lambda pair: -pair[1]['score'])
        ranked = [hit for _, hit in ordered[:limit]]
        # Otherwise even a perfect title match loses to six weak evidence
        # hits solely because of the source weights. Reserve at most one slot.
        terms = {q.casefold() for q in queries}
        exact = next((hit for key, hit in ordered if key[0] == 'wiki'
                      and hit['title'].strip().casefold() in terms), None)
        if exact and ranked and exact not in ranked:
            ranked[-1] = exact
        return {'schema': 'tcode.knowledge-search.v1', 'items': ranked, 'queries': queries,
                'scope': ('当前用户、当前工作区' + (' Wiki、' if self.wiki is not None else '的')
                          + ('个人研究经验、' if self.personal_notes else '') + '证据和历史课题（含归档课题）'),
                'projects_scanned': min(len(projects), 50),
                'next_project_offset': project_offset + 50 if len(projects) > 50 else None,
                'retrieval': {'wiki_modes': sorted(modes), 'query_expansion': len(queries) > 1, 'degraded': bool(warnings)},
                'warnings': list(dict.fromkeys(warnings)),
                'notice': '搜索摘要不能代替核对。先用 read 读取少量命中来源及关联依据，再引用回答；未命中不证明资料不存在。'}
