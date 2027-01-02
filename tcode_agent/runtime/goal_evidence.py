"""Private citation handoff for evidence-dependent goal chat replies."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..mcp.research_roles import recorded
from .read_material import MAX_MATERIAL, NamedReads, extra_goal_context, local_receipt_path, partial_read

_OPEN = re.compile(r'(?im)^\s*<goal_evidence\b[^>\n]*>')
_UNWRAPPED = re.compile(r'(?m)^[ \t]*\[\s*\{\s*"(?:claim|call_id|quote)"\s*:')
_CLOSE = '</goal_evidence>'
_MAX_ROWS = 12
_MAX_BLOCK = 16_000
_READ_LINE = re.compile(r'(?m)^\s*\d+: ')
_INLINE = re.compile(
    r'(?<![`\\A-Za-z0-9_])`([^`\r\n]+)(?<!\\)`(?![`A-Za-z0-9_])'
    r'|(?<![\*\\A-Za-z0-9_])\*\*([^\*\r\n]+)\*\*(?![\*A-Za-z0-9_])'
)
_JSON_FIELD = re.compile(r'^"(?:[^"\\]|\\.)*"\s*:')
_JOB_REF = re.compile(r'(?<![A-Za-z0-9_-])LOCAL-[\w-]{1,100}(?![\w-])')
_MEASUREMENT = re.compile(
    r'(?<![A-Za-z0-9_.-])([a-zA-Z_][a-zA-Z0-9_-]{0,63})\s*=\s*'
    r'(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)(?=$|[\s,，、。;；|）)\]])'
)


def _rendered_text(text):
    """Unwrap paired markup in the answer only. Never normalize a source quotation this way."""
    return ' '.join(_INLINE.sub(lambda m: m.group(1) or m.group(2), text).split())


def _json_object(text):
    """Keep string whitespace and numeric literals exact when comparing a whole JSON field."""
    if not text.lstrip().startswith('{'):
        return None

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('ambiguous key')
        return obj

    def number(token):
        # A tuple cannot collide with any decoded JSON value, including true.
        if token in ('NaN', 'Infinity', '-Infinity'):
            raise ValueError('invalid number')
        return (token,)

    try:
        return json.loads(text, object_pairs_hook=unique, parse_int=number, parse_float=number, parse_constant=number)
    except (ValueError, RecursionError):
        return None


def _contains_json_field(fields, claim):
    part = _json_object('{' + claim + '}')
    if not part or len(part) != 1:
        return False
    key, value = next(iter(part.items()))
    pending = [fields]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if key in item and item[key] == value:
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def split_goal_evidence(content: str, *, observed_ids=()) -> tuple[str, list[dict[str, str]], bool]:
    """Remove the private suffix before emitting or persisting the reply."""
    start = _OPEN.search(content)
    unwrapped = not start
    if unwrapped:
        # Some models omit both tags. Only recognise a separate, trailing array
        # after prose, bound to real tool IDs. Never eat a requested JSON reply.
        if not observed_ids or '"call_id"' not in content:
            return content, [], False
        start = _UNWRAPPED.search(content, max(0, len(content) - _MAX_BLOCK))
    if not start:
        return content, [], False
    visible = content[:start.start()].rstrip()
    tail = content[start.start() if unwrapped else start.end():].strip()
    if len(tail) > _MAX_BLOCK or (not unwrapped and not tail.endswith(_CLOSE)):
        return visible, [], True
    try:
        rows = json.loads(tail if unwrapped else tail[:-len(_CLOSE)])
    except (ValueError, RecursionError):
        return (content, [], False) if unwrapped else (visible, [], True)
    if unwrapped and (not visible or not isinstance(rows, list) or not rows
                      or not all(isinstance(row, dict) and row.keys() == {'claim', 'call_id', 'quote'}
                                 and isinstance(row['call_id'], str) and row['call_id'] in observed_ids
                                 for row in rows)):
        return content, [], False
    if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_ROWS:
        return (content, [], False) if unwrapped else (visible, [], True)
    valid = [row for row in rows if isinstance(row, dict) and row.keys() == {'claim', 'call_id', 'quote'}
             and all(isinstance(row[key], str) and 0 < len(row[key].strip()) <= limit
                     for key, limit in (('claim', 240), ('call_id', 160), ('quote', 480)))]
    if unwrapped and len(valid) != len(rows):
        return content, [], False
    return visible, valid, len(valid) != len(rows)


def is_observed_record(call) -> bool:
    state = getattr(call, 'state', None)
    metadata = getattr(call, 'metadata', None) or {}
    return (getattr(state, 'value', state) == 'completed' and not getattr(call, 'error', None)
            and not metadata.get('execution_skipped')
            and metadata.get('semantic_disposition') != 'superseded_neutral')


def measurement_sources(candidate, entries, existing=0):
    """Quote one unique source row for explicitly labelled values on a single job line.

    Never infer a job from position, a rounded number, a comparison or another line.
    The ordinary resolver must still check the claim and quote against the ledger.
    """
    if not entries or 'LOCAL-' not in candidate:
        return [], False
    from .async_completion import compact_job_result

    tables = {}
    for entry in entries:
        if (entry.status != 'completed' or entry.truncated or not entry.references.get('async_result')
                or entry.tool_name != 'mcp_job-protocol-mcp_collect_job_result'):
            continue
        data = json.loads(entry.content_preview).get('rows')
        if not isinstance(data, list) or not data or not all(isinstance(r, dict) for r in data):
            continue
        keys = {k for row in data for k, value in row.items() if type(value) in (int, float)}
        if len(keys) >= 2:
            tables[entry.call_id] = data, keys
    if not tables:
        return [], False
    hints, mismatch = [], False
    for line in candidate.splitlines():
        refs = set(_JOB_REF.findall(line))
        if len(refs) != 1 or (ref := refs.pop()) not in tables:
            continue
        data, keys = tables[ref]
        fields = [m for m in _MEASUREMENT.finditer(_rendered_text(line)) if m[1] in keys]
        if len(fields) < 2 or len({m[1] for m in fields}) != len(fields):
            continue
        matches = [row for row in data if all(
            type(row.get(m[1])) in (int, float) and json.dumps(row[m[1]]) == m[2] for m in fields)]
        if len(matches) != 1:
            mismatch = True
            continue
        quote = compact_job_result(matches[0])
        if 24 <= len(quote) <= 480:
            for field in fields:
                hint = dict(claim=field[0], call_id=ref, quote=quote)
                if existing + len(hints) < _MAX_ROWS and hint not in hints:
                    hints.append(hint)
    return hints, mismatch


def resolve_goal_evidence(candidate, rows, messages, *, requested_reads=(), async_results=()):
    """Resolve only against this goal's preserved, successful tool results."""
    records = {entry.call_id: (entry, entry.content_preview, '') for entry in async_results
               if entry.status == 'completed' and not entry.truncated and entry.references.get('async_result')}
    for message in messages:
        if message.role != 'tool':
            continue
        for call in message.tool_calls or []:
            if call.call_id and is_observed_record(call):
                # A provider ID reused for different messages is ambiguous.
                page = (call.metadata or {}).get('public_browser_evidence') if call.tool_name == 'task' else None
                body = str(page.get('text') or '') if isinstance(page, dict) else str(message.content or '')
                title = str(page.get('title') or '')[:240] if isinstance(page, dict) else ''
                records[call.call_id] = None if call.call_id in records else (call, body, title)
    normalize = lambda value: ' '.join(value.split())
    visible = normalize(candidate)
    rendered = _rendered_text(candidate)
    fields = _json_object(candidate)
    resolved, invalid, seen = [], False, set()
    for row in rows:
        claim, quote = normalize(row['claim']), normalize(row['quote'])
        ref = row['call_id'].strip()
        record = records.get(ref)
        if not record or not claim:
            invalid = True
            continue
        call, body, title = record
        title_match = bool(title and quote == normalize(title))
        # A browser title is an exact observed field, not a short page excerpt.
        matches = claim in visible
        if (call.tool_name == 'read' and ref in requested_reads and _JSON_FIELD.match(claim)
                and visible.startswith('{') and visible.endswith('}')):
            # Quoting "count":1 must not match "count":12 or "count":true.
            claim = row['claim'].strip()
            matches = _contains_json_field(fields, claim)
        elif not matches and fields is None:
            # Bold labels and inline code are presentation, independent of
            # which tool supplied the evidence. The quote itself stays exact.
            plain = _rendered_text(row['claim'])
            matches = bool(plain and plain in rendered)
            # The same clause may end with a full stop in the citation and a
            # separator in a sentence. Do not drop a word or a question mark.
            if not matches and ref in requested_reads and len(plain) > 1 and plain[-1] in '。；':
                matches = any(plain[:-1] + end in rendered for end in '。；')
        title_claim = title_match and quote in claim
        local_lines = _READ_LINE.sub('', body) if call.tool_name == 'read' else ''
        # A whole named file can be shorter than the excerpt floor. The
        # host-generated identifier and line numbers are never source text.
        whole_file = False
        if call.tool_name == 'read' and ref in requested_reads and local_lines.strip():
            raw = row['quote'].strip().removeprefix(f'[目标证据记录标识: {ref}]\n')
            if normalize(raw) in {normalize(body), normalize(local_lines)}:
                quote = normalize(local_lines)
                whole_file = True
        short_record = (local_lines != body and bool(re.fullmatch(r'[^\s:：]{2,32}[:：]\s*\S.{3,}', quote))
                        and quote in {normalize(line) for line in local_lines.splitlines()})
        if not matches or (
                len(quote) < 24 and not (title_claim or short_record or whole_file)):
            invalid = True
            continue
        if (claim, ref, quote) in seen:
            continue
        seen.add((claim, ref, quote))
        numbered_read = call.tool_name == 'read' and quote in normalize(local_lines)
        if not title_claim and not numbered_read and quote not in normalize(body):
            invalid = True
            continue
        args = getattr(call, 'arguments', None) or {}
        # A section index is not source prose. Abstract bindings may support
        # abstract-level claims; the verifier must not treat them as body text.
        section = str(args.get('section') or '')[:256] if call.tool_name == 'webfetch' else ''
        if call.tool_name == 'webfetch' and args.get('view') == 'sections':
            invalid = True
            continue
        if call.tool_name == 'webfetch' and args.get('view') == 'evidence':
            # Recover the heading of the exact returned paragraph, including
            # when the caller searched across all sections.
            headings = {match.group(1) for match in re.finditer(r'(?ms)^\[([^\]\n]+)\]\n(.*?)(?=\n\n\[|\Z)', body)
                        if quote in normalize(match.group(0))}
            if len(headings) == 1:
                section = next(iter(headings))[:256]
            elif len(headings) > 1:
                invalid = True
                continue
        resolved.append({'claim': claim, 'call_id': ref, 'quote': quote, 'section': '页面标题' if title_claim else section,
                         'source_tool': call.tool_name})
    return resolved, invalid


def repair_source_covered(source, bindings, *, ledger=None):
    """Allow separate literal excerpts to cover the same verified source span."""
    required = ' '.join(source['quote'].split())
    if not required:
        return False
    covered = set()
    for binding in bindings:
        if binding['call_id'] != source['call_id']:
            continue
        quote = ' '.join(binding['quote'].split())
        if not quote:
            continue
        if required in quote:
            return True
        index = required.find(quote)
        if index != -1 and index == required.rfind(quote):
            covered.update(range(index, index + len(quote)))
    if all(char.isspace() or idx in covered for idx, char in enumerate(required)):
        return True

    # A quote may extend past the boundary of the repair preview. Resolve
    # overlapping spans against one intact, explicitly requested read only.
    entries = [e for e in getattr(ledger, 'entries', ()) if e.call_id == source['call_id']]
    if len(entries) != 1:
        return False
    entry = entries[0]
    if (entry.tool_name != 'read' or entry.status != 'completed' or entry.truncated
            or not entry.references.get('requested_read')):
        return False
    raw = _READ_LINE.sub('', entry.content_preview).strip()
    full = ' '.join(raw.split())
    start = full.find(required)
    if start == -1 or start != full.rfind(required):
        return False
    positions = set()
    for row in bindings:
        if row['call_id'] != entry.call_id:
            continue
        quote = ' '.join(row['quote'].split())
        index = full.find(quote)
        if quote and index != -1 and index == full.rfind(quote):
            positions.update(range(index, index + len(quote)))

    def complete(start, end):
        return all(full[i].isspace() or i in positions for i in range(start, end))

    if complete(start, start + len(required)):
        return True
    # For a structured document, quoting the entire non-empty payload also
    # suffices. Only the outermost delimiters are framing. Every key, value,
    # separator, nested delimiter and their order must still be accounted for.
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return isinstance(payload, (dict, list)) and bool(payload) and complete(1, len(full) - 1)


def _paper_excerpt(call, quote):
    """A repair hint must come from one title or abstract, never the envelope or another hit."""
    meta = call.metadata or {}
    result = meta.get('structuredContent')
    raw = meta.get('raw_mcp_result')
    if (meta.get('isError') or isinstance(raw, dict) and raw.get('isError')
            or not isinstance(result, dict) or result.get('ok') is not True):
        return False
    papers = result.get('papers') if recorded(call) == 'search' else [result.get('paper')]
    return isinstance(papers, list) and any(
        quote in ' '.join(field.split())
        for paper in papers if isinstance(paper, dict) and paper.get('title')
        for field in (paper.get('title'), paper.get('abstract')) if isinstance(field, str)
    )


def verified_repair_sources(rows, messages, *, requested_reads=(), async_results=()):
    """A review hint is not evidence: recover every quoted omission or decline."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_ROWS:
        return []
    # A single table can need more than four claim bindings. Only allow
    # that for the already bounded set of attested Job Protocol results.
    async_ids = {entry.call_id for entry in async_results if entry.references.get('async_result')}
    sources = []
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {'call_id', 'quote'}
                or not all(isinstance(row[k], str) and 0 < len(row[k]) <= limit
                           for k, limit in (('call_id', 160), ('quote', 480)))):
            return []
        found, bad = resolve_goal_evidence(row['quote'], [dict(row, claim=row['quote'])], messages,
                                           requested_reads=requested_reads, async_results=async_results)
        if bad or not found:
            return []
        if row['call_id'] in async_ids and found[0]['source_tool'] == 'mcp_job-protocol-mcp_collect_job_result':
            if row not in sources:
                sources.append(dict(row))
            continue
        if len(rows) > 4:
            return []
        matches = [call for msg in messages if msg.role == 'tool' for call in msg.tool_calls or []
                   if call.call_id == row['call_id']]
        if len(matches) != 1 or matches[0].compacted_at or (matches[0].metadata or {}).get('synthetic'):
            return []
        if matches[0].tool_name == 'task' and not isinstance((matches[0].metadata or {}).get('public_browser_evidence'), dict):
            return []
        if found[0]['source_tool'] != matches[0].tool_name:
            return []
        if matches[0].tool_name not in {'read', 'webfetch', 'task'} and (
            recorded(matches[0]) not in {'search', 'resolve'} or not _paper_excerpt(matches[0], found[0]['quote'])
        ):
            return []
        sources.append({key: found[0][key] for key in ('call_id', 'quote')})
    return sources


def observed_repair_sources(candidate, messages, *, requested_reads=()):
    """Supply literal observations for one text-only repair, never a new tool call."""
    sources = []
    visible = ' '.join(candidate.split())
    for message in reversed(messages):
        if message.role != 'tool':
            continue
        for call in message.tool_calls or []:
            if not is_observed_record(call) or call.compacted_at or (call.metadata or {}).get('synthetic'):
                continue
            quotes = []
            if call.tool_name == 'read':
                if _READ_LINE.search(message.content or ''):
                    text = _READ_LINE.sub('', message.content).strip()
                    # Apply the quotation budget to the same normalized text
                    # used by the verifier so indentation cannot cut a value.
                    if call.call_id in requested_reads:
                        text = ' '.join(text.split())
                    quotes.append(text[:480])
            elif call.tool_name == 'task':
                page = (call.metadata or {}).get('public_browser_evidence')
                if isinstance(page, dict):
                    title = str(page.get('title') or '').strip()[:240]
                    if title and ' '.join(title.split()) in visible:
                        quotes.append(title)
                    for sentence in re.split(r'(?<=[.!?。])\s+|\n+', str(page.get('text') or '')[:4000]):
                        sentence = ' '.join(sentence.split())
                        if 24 <= len(sentence) <= 480 and sentence in visible:
                            quotes.append(sentence)
                            break
            for quote in quotes:
                if not quote:
                    continue
                rows = verified_repair_sources([{'call_id': call.call_id, 'quote': quote}], messages,
                                               requested_reads=requested_reads)
                for row in rows:
                    if row not in sources:
                        sources.append(row)
                        if len(sources) == 4:
                            return sources
    return sources


def read_only_chat_requested(objective, *, ordinary=False):
    return (bool(re.search(r'只读|仅阅读|仅读取|read[ -]only', objective, re.I))
            and (ordinary or bool(re.search(r'聊天|直接回复|答复中|in (?:the )?chat|reply (?:with|in)', objective, re.I)))
            and not re.search(r'写入|另存|保存到|修改文件|创建文件|执行命令|提交作业|\b(?:save|write|submit|create)\b',
                              objective, re.I))


def _repeated_window(previous, call, text, *, is_input):
    """Require a literal consecutive window or the first empty page after a full receipt."""
    if not partial_read(call):
        return text == previous
    args, meta = call.arguments or {}, call.metadata or {}
    # Older host input receipts may have line numbers but no cursor.
    # Keep supporting literal excerpts, never an empty probe or an output.
    legacy = (is_input and text and not meta.get("sandbox") and meta.get("totalLinesKnown") is True
              and "offset" not in args and "offset" not in meta and "truncated" not in meta)
    numbered = re.match(r"([1-9][0-9]{0,5}): ", text) if legacy else None
    offset = int(numbered[1]) if numbered else args.get("offset", meta.get("offset", 1))
    limit = args.get("limit", meta.get("limit"))
    if (type(offset) is not int or offset < 1 or meta.get("offset", offset) != offset
            or meta.get("prefixOmitted", bool(numbered)) is not (offset > 1)
            or getattr(call, "truncated", False) or args.get("columnOffset")
            or any(meta.get(k) for k in ("columnOffset", "charTruncated", "partialLineTruncated"))
            or (limit is not None and (type(limit) is not int or limit < 1))):
        return False
    lines = previous.removesuffix("\n").split("\n")
    if (not all(line.startswith(f"{n}: ") for n, line in enumerate(lines, 1))
            or meta.get("totalLines") not in (None, len(lines))):
        return False
    window = text.removesuffix("\n").split("\n") if text else []
    start = offset - 1
    more = start + len(window) < len(lines)
    return (start <= len(lines) and (bool(window) or start == len(lines))
            and lines[start:start + len(window)] == window
            and (limit is None or len(window) == min(limit, len(lines) - start))
            and (numbered is not None or meta.get("hasMore") is more and meta.get("truncated") is more)
            and (more or not meta.get("lineLimitTruncated")))


def _without_duplicate_reads(messages, root, output, eof_reads=None):
    """Never carry a read across a write or allow a partial read to seed a full one."""
    from ..learning.observations import receipt_state

    full = {}
    written = False
    for message in messages:
        calls = message.tool_calls if message.role == "tool" else None
        for item in calls or ():
            if item.tool_name in {"write", "edit", "multiedit"}:
                full.pop(output, None)
                if eof_reads is not None:
                    eof_reads.clear()
                written = receipt_state(item) == "completed"
        call = calls[0] if calls and len(calls) == 1 else None
        if not (call and call.tool_name == "read" and call.call_id and receipt_state(call) == "completed"):
            if call and call.tool_name == "read":
                full.pop(local_receipt_path(root, call), None)
            yield message
            continue
        path = local_receipt_path(root, call)
        text = message.content
        if (not path or (path == output and not written) or not isinstance(text, str)
                or len(text) > MAX_MATERIAL or getattr(call, "output", None) not in (None, text)):
            yield message
            continue
        previous = full.get(path)
        if previous and _repeated_window(previous[1], call, text, is_input=path != output):
            # Keep the separate action visible without treating an empty
            # page as a complete file or adding it to the learning sample.
            if path == output and not text and eof_reads is not None:
                # _repeated_window has checked this offset against the full body.
                offset = (call.arguments or {}).get("offset", (call.metadata or {}).get("offset"))
                eof_reads[previous[0]] = (call.call_id, offset)
            continue
        if text and not partial_read(call):
            full[path] = (call.call_id, text)
        yield message


def _requested_reads(goal, messages, root, *, ordinary=False, file_delivery=False, eof_reads=None):
    """Resolve only complete, explicit current-revision reads. Keep host paths private."""
    from ..learning.observations import receipt_state

    objective = goal.get('objective') or ''
    if not root or extra_goal_context(goal):
        return {}
    if not file_delivery and not read_only_chat_requested(objective, ordinary=ordinary):
        return {}
    reads = {}
    size = 0
    named = NamedReads(Path(root).resolve(), objective)
    if file_delivery and not ordinary:
        # The per-turn verifier and the supervisor must see the same set of
        # proven reads. Reject ambiguous IDs before filtering any repetitions.
        messages = list(messages)
        ids = [c.call_id for m in messages if m.role == "tool" for c in m.tool_calls or () if c.call_id]
        if len(ids) != len(set(ids)):
            return {}
        outputs = {local_receipt_path(named.root, c) for m in messages if m.role == "tool"
                   for c in m.tool_calls or () if c.tool_name in {"write", "edit", "multiedit"}
                   and receipt_state(c) == "completed"}
        if len(outputs) == 1 and None not in outputs:
            messages = _without_duplicate_reads(messages, named.root, outputs.pop(), eof_reads)
    pending = {}
    for message in messages:
        if message.role != 'tool':
            continue
        for call in message.tool_calls or []:
            state = receipt_state(call)
            if file_delivery and call.tool_name in {'write', 'edit', 'multiedit'}:
                # The artifact verifier checks writes independently. Never use
                # a write request or its approval as evidence of file contents.
                if pending and state == 'completed' and len(message.tool_calls) == 1:
                    path = local_receipt_path(named.root, call)
                    if path in pending:
                        pending[path] = True
                continue
            # An existence check may legitimately fail before creation. Keep
            # the error in the ledger and require a later complete readback.
            if file_delivery and call.tool_name == 'read' and state == 'error':
                path = local_receipt_path(named.root, call)
                if not path or len(message.tool_calls) != 1 or not call.call_id:
                    return {}
                pending[path] = False
                continue
            if call.tool_name not in {'read', 'glob', 'goal_checkpoint'} or state != 'completed':
                return {}
            if call.tool_name == 'read':
                name = named.add(call)
                body = message.content
                if (not name or not call.call_id or call.call_id in reads or len(message.tool_calls) != 1
                        or (file_delivery and not ordinary and getattr(call, "output", None) not in (None, body))
                        or not isinstance(body, str) or not body.strip() or '[truncated]' in body.lower()):
                    return {}
                size += len(body)
                if size > MAX_MATERIAL:
                    return {}
                if pending:
                    path = local_receipt_path(named.root, call)
                    if pending.get(path):
                        del pending[path]
                reads[call.call_id] = (name, body)
    return reads if not pending and named.complete() and 1 <= len(reads) <= 4 else {}


def attach_ordinary_reads(ledger, messages, root, *, file_delivery=False):
    """Only the current unambiguous user request can identify inputs for ordinary chat review."""
    from ..message_context import is_native_outcome_repair, is_real_user_message

    if not messages or not is_real_user_message(messages[0]):
        return
    user = messages[0]
    metadata = user.metadata or {}
    if (not isinstance(metadata, dict) or not isinstance(user.content, str) or getattr(user, 'input_images', None)
            or any(metadata.get(k) for k in ('goal_id', 'superseded_by_guidance', 'guidance', 'subtask_resume_origin',
                                             'attachments', 'async_completion_receipt'))
            or any(m.role == 'user' and not is_native_outcome_repair(m) for m in messages[1:])):
        return
    reads = _requested_reads({**metadata, 'objective': user.content}, messages, root,
                             ordinary=True, file_delivery=file_delivery)
    _attach_reads(ledger, reads)


def matches_goal_round(meta, goal):
    """Bind both the turn evidence and any later learning to the same supervisor run."""
    return (isinstance(meta, dict) and isinstance(goal, dict)
            and meta.get('internal') is True and meta.get('purpose') == 'goal_continuation'
            and bool(meta.get('goal_id')) and meta['goal_id'] == goal.get('id')
            and bool(meta.get('goal_round_id')) and [meta['goal_round_id']] == (goal.get('run_ids') or [])[-1:]
            and meta.get('goal_revision') == goal.get('revision', 1)
            and meta.get('goal_guidance_version') == goal.get('guidance_version', 0))


def attach_goal_turn_reads(ledger, messages, session, *, file_history=None):
    """Let file review see named inputs read in preceding rounds of the same goal."""
    goal = (getattr(session, 'metadata', None) or {}).get('goal_mode')
    if not isinstance(goal, dict) or goal.get('status') != 'running' or not messages:
        return
    user = messages[0]
    meta = user.metadata or {}
    if (user.role != 'user' or not matches_goal_round(meta, goal)
            or meta.get('goal_source_followup') or getattr(user, 'input_images', None)
            or any(m.role == 'user' for m in messages[1:])):
        return
    root = getattr(session, 'workdir', None)
    if file_history is None:
        attach_requested_reads(ledger, goal, messages, root)
        return

    # Only import read receipts, never earlier writes, approvals or chat prose.
    # Walk contiguous, host-bound rounds backwards. A revision or unrelated
    # user turn is a hard boundary, even if it mentions the very same path.
    from .evidence_ledger import EvidenceLedger

    end = len(file_history)
    runs = goal["run_ids"][:-1]
    for i in range(end - 1, -1, -1):
        if not runs:
            break
        if file_history[i].role != 'user':
            continue
        prior = file_history[i].metadata or {}
        if (not matches_goal_round(prior, {**goal, "run_ids": runs}) or prior.get('superseded_by_guidance')
                or prior.get('goal_source_followup') or getattr(file_history[i], 'input_images', None)):
            break
        end = i
        runs = runs[:-1]
    earlier = file_history[end:]
    eof_reads = {}
    reads = _requested_reads(goal, [*earlier, *messages], root, file_delivery=True, eof_reads=eof_reads)
    if not reads:
        return
    previous = [e for e in EvidenceLedger.from_messages(earlier).entries if e.call_id in reads]
    combined = EvidenceLedger(entries=[*previous, *ledger.entries])
    if _attach_reads(combined, reads, eof_reads=eof_reads):
        ledger.entries[:0] = previous


def attach_requested_reads(ledger, goal, messages, root):
    reads = _requested_reads(goal, messages, root, ordinary=ledger.ordinary_source_review)
    return _attach_reads(ledger, reads)


def _attach_reads(ledger, reads, *, eof_reads=None):
    """Keep the bounded set of requested inputs intact in the verifier view.

    Only restore a matching, complete receipt. A label is not a claim binding.
    """
    if not reads:
        return frozenset()
    matches = [e for e in ledger.entries if e.call_id in reads]
    if (len(matches) != len(reads) or {e.call_id for e in matches} != set(reads)
            or any(e.tool_name != 'read' or e.status != 'completed'
                   or e.content_hash != hashlib.sha256(reads[e.call_id][1].encode('utf-8', errors='ignore')).hexdigest()
                   for e in matches)):
        return frozenset()
    for entry in matches:
        name, body = reads[entry.call_id]
        entry.references['requested_read'] = name
        entry.content_preview = body
        entry.truncated = False
        if eof_reads and entry.call_id in eof_reads:
            # The empty entry alone has no words for the verifier's
            # relevance filter. Bind its receipt to the preceding full read.
            call_id, offset = eof_reads[entry.call_id]
            tail = [e for e in ledger.entries if e.call_id == call_id]
            if (len(tail) == 1 and tail[0].tool_name == 'read' and tail[0].status == 'completed'
                    and not tail[0].truncated and not tail[0].content_preview
                    and tail[0].content_hash == hashlib.sha256(b'').hexdigest()
                    and ledger.entries.index(entry) < ledger.entries.index(tail[0])):
                entry.references['subsequent_eof_read'] = {
                    'call_id': call_id, 'offset': offset, 'lines_returned': 0, 'has_more': False,
                }
    return frozenset(reads)


def premature_checkpoint(checkpoint, validation):
    """A terminal checkpoint alone is not the promised chat answer."""
    return (checkpoint.get('state') == 'complete' and validation.get('validator') == 'semantic'
            and validation.get('verdict') in {'repair', 'partial'} and bool(validation.get('missing_deliverables'))
            and not any(validation.get(k) for k in ('needs_user_confirmation', 'confirmation_requested',
                                                     'unsupported_claims', 'superseded')))


def missing_reply_sources(goal, messages, root):
    """Recover a self-contained read-only chat result."""
    reads = _requested_reads(goal, messages, root)
    if not reads:
        return []
    sources = observed_repair_sources('', messages, requested_reads=reads)
    return sources if {row['call_id'] for row in sources} == set(reads) else []
