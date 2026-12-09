"""Private citation handoff for evidence-dependent goal chat replies."""
from __future__ import annotations

import json
import re

_OPEN = re.compile(r'(?im)^\s*<goal_evidence\b[^>\n]*>')
_CLOSE = '</goal_evidence>'
_MAX_ROWS = 12
_MAX_BLOCK = 16_000
_READ_LINE = re.compile(r'(?m)^\s*\d+: ')


def split_goal_evidence(content: str) -> tuple[str, list[dict[str, str]], bool]:
    """Remove the private suffix before emitting or persisting the reply."""
    start = _OPEN.search(content)
    if not start:
        return content, [], False
    visible = content[:start.start()].rstrip()
    tail = content[start.end():].strip()
    if len(tail) > _MAX_BLOCK or not tail.endswith(_CLOSE):
        return visible, [], True
    try:
        rows = json.loads(tail[:-len(_CLOSE)])
    except (ValueError, RecursionError):
        return visible, [], True
    if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_ROWS:
        return visible, [], True
    valid = [row for row in rows if isinstance(row, dict) and row.keys() == {'claim', 'call_id', 'quote'}
             and all(isinstance(row[key], str) and 0 < len(row[key].strip()) <= limit
                     for key, limit in (('claim', 240), ('call_id', 160), ('quote', 480)))]
    return visible, valid, len(valid) != len(rows)


def is_observed_record(call) -> bool:
    state = getattr(call, 'state', None)
    metadata = getattr(call, 'metadata', None) or {}
    return (getattr(state, 'value', state) == 'completed' and not getattr(call, 'error', None)
            and not metadata.get('execution_skipped')
            and metadata.get('semantic_disposition') != 'superseded_neutral')


def resolve_goal_evidence(candidate, rows, messages):
    """Resolve only against this goal's preserved, successful tool results."""
    records = {}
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
        formatted_claim = ((bool(title) or call.tool_name == 'read')
                           and claim.replace('**', '') in visible.replace('**', ''))
        title_claim = title_match and quote in claim
        local_lines = _READ_LINE.sub('', body) if call.tool_name == 'read' else ''
        short_record = (local_lines != body and bool(re.fullmatch(r'[^\s:：]{2,32}[:：]\s*\S.{3,}', quote))
                        and quote in {normalize(line) for line in local_lines.splitlines()})
        if (claim not in visible and not formatted_claim) or (len(quote) < 24 and not (title_claim or short_record)):
            invalid = True
            continue
        if (claim, ref, quote) in seen:
            continue
        seen.add((claim, ref, quote))
        numbered_read = call.tool_name == 'read' and quote in normalize(local_lines)
        if not title_claim and not numbered_read and quote not in normalize(body):
            invalid = True
            continue
        args = call.arguments or {}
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


def repair_source_covered(source, bindings):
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
        for match in re.finditer(re.escape(quote), required):
            covered.update(range(match.start(), match.end()))
    return all(char.isspace() or idx in covered for idx, char in enumerate(required))


def verified_repair_sources(rows, messages):
    """A review hint is not evidence: recover every quoted omission or decline."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
        return []
    sources = []
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != {'call_id', 'quote'}
                or not all(isinstance(row[k], str) and 0 < len(row[k]) <= limit
                           for k, limit in (('call_id', 160), ('quote', 480)))):
            return []
        found, bad = resolve_goal_evidence(row['quote'], [dict(row, claim=row['quote'])], messages)
        if bad or not found or found[0]['source_tool'] not in {'read', 'webfetch', 'task'}:
            return []
        matches = [call for msg in messages if msg.role == 'tool' for call in msg.tool_calls or []
                   if call.call_id == row['call_id']]
        if len(matches) != 1 or matches[0].compacted_at or (matches[0].metadata or {}).get('synthetic'):
            return []
        if matches[0].tool_name == 'task' and not isinstance((matches[0].metadata or {}).get('public_browser_evidence'), dict):
            return []
        sources.append({key: found[0][key] for key in ('call_id', 'quote')})
    return sources


def observed_repair_sources(candidate, messages):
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
                    quotes.append(_READ_LINE.sub('', message.content).strip()[:480])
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
                rows = verified_repair_sources([{'call_id': call.call_id, 'quote': quote}], messages)
                for row in rows:
                    if row not in sources:
                        sources.append(row)
                        if len(sources) == 4:
                            return sources
    return sources
