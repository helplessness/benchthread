"""Scored retrieval for the four writable memory scopes only."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import math
import os
import re
import unicodedata

from . import usage
from .conventions import convention, field_suffix, mentions_field, other_project, plain_entry, subject
from .embedding_provider import EmbeddingProvider
from .indexing import _record_digests
from .retriever import (
    HASH_EMBEDDING_VERSION, _hashed_embedding, build_embedding_with_version,
    build_embeddings_with_version, cosine_similarity,
)
from .vector_store import FaissVectorStore

_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")
_WORD = re.compile(r"\w+", re.UNICODE)
_QUESTION = re.compile(
    r"请问|请帮我|为什么|是否|需要|可以|应该|使用|采用|"
    r"(?:要|用|是用|在)?(?:怎么(?:样)?|如何|什么|哪[些个种里儿])"
)
_STOP = frozenset("the a an of in to is are how what which where can should do does for and".split())


def _option(name, default, maximum):
    try:
        value = float(os.environ.get(name, default))
        if math.isfinite(value) and 0 <= value <= maximum:
            return value
    except ValueError:
        pass
    return default


def detail_threshold():
    return _option("TCODE_MEMORY_DETAIL_MIN_SCORE", 0.78, 1)


def _normalized(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _terms(text):
    """Keep identifiers intact and split Han runs into overlapping character pairs."""
    tokens = set(_WORD.findall(_HAN.sub(" ", text))) - _STOP
    for run in _HAN.findall(text):
        for part in _QUESTION.split(run):
            part = part.strip("的呢吗吧了是")
            if len(part) == 1 and part not in "用在要":
                tokens.add(part)
            tokens.update(part[i:i+2] for i in range(len(part) - 1))
    return tokens


def vector_text(text):
    """Give the local hash encoder word boundaries without changing model inputs."""
    return _HAN.sub(lambda match: " " + " ".join(match[0]) + " ", text) if _HAN.search(text) else text


def index_text_getter(workdir):
    local = not EmbeddingProvider.is_enabled(workdir)

    def get(item):
        text = item.search_text or item.content
        return vector_text(text) if local else text
    return get


def _similarities(entries, query, base, workdir):
    """Use the verified subset of the index. Never compare different vector versions."""
    text_for = index_text_getter(workdir)
    query_text = query if EmbeddingProvider.is_enabled(workdir) else vector_text(query)
    vector, version = build_embedding_with_version(query_text, workdir=workdir)
    local = version == HASH_EMBEDDING_VERSION
    ids = [item.id for item in entries]
    texts = [text_for(item) for item in entries]
    scores = {}
    if FaissVectorStore.available():
        try:
            scores = dict(FaissVectorStore.search(
                base_path=base, query_vector=vector, limit=len(ids),
                expected_embedding_version=version, allowed_ids=set(ids),
                expected_digests=dict(zip(ids, _record_digests(ids, texts))),
            ))
        except (OSError, ValueError, RuntimeError, ImportError):
            pass
    missing = [(key, text) for key, text in zip(ids, texts) if key not in scores]
    if missing:
        if local:
            vectors = (_hashed_embedding(text) for _, text in missing)
        else:
            vectors, generated = build_embeddings_with_version([text for _, text in missing], workdir=workdir)
            if version != generated:
                return scores, local
        norm = math.hypot(*vector)
        for (key, _), other in zip(missing, vectors):
            if len(vector) == len(other) and (scale := norm * math.hypot(*other)):
                scores[key] = cosine_similarity(vector, other) / scale
    return scores, local


def _lexical_scores(entries, query, tokens):
    """Discount ubiquitous terms within the filtered scope, without a second index."""
    scores, partial = {}, {}
    frequency = Counter()
    for item in entries:
        text = _normalized(item.search_text or item.content)
        matches = tokens.intersection(_terms(text))
        if len(query) == 1 and _HAN.fullmatch(query) and query in text:
            matches.add(query)
        frequency.update(matches)
        if query == _normalized(item.content):
            scores[item.id] = 1.0
        elif len(matches) == len(tokens):
            scores[item.id] = 0.92 if query in text else 0.85
        elif matches:
            partial[item.id] = matches
        else:
            scores[item.id] = 0.0
    # Smooth rare and absent terms alike in small stores. An identifier is
    # more specific than one of several overlapping character pairs.
    weights = {}
    for token in tokens:
        relative_frequency = frequency[token] / max(8, len(entries))
        rarity = min(1.0, 0.25 + 1.5 * (1 - relative_frequency))
        weights[token] = rarity * (1 if _HAN.fullmatch(token) else 2)
    total = sum(weights.values())
    for key, found in partial.items():
        coverage = sum(weights[token] for token in found) / total
        scores[key] = min(0.75, 0.94 * coverage)
    return scores


def _weight(item, now, days, *, full_match):
    freshness = 1.0
    stamp = item.last_hit_at or item.updated_at or item.created_at
    if days and stamp:
        try:
            age = (now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() / 86400
            # A rare, fully matched phrase should still beat a recent
            # partial match. Explicit negative feedback applies to both.
            penalty = 0.125 if full_match else 0.5
            freshness = 1 - penalty * (1 - 2 ** (-max(0, age) / days))
        except (ValueError, OverflowError, TypeError):
            pass
    positive, negative = item.helpful_count, item.unhelpful_count
    feedback = (0.15 * positive - 0.70 * negative) / (1 + positive + negative)
    frequency = min(0.05, 0.01 * math.log2(1 + item.hit_count))
    return freshness * (1 + feedback + frequency)


def select(manager, entries, query, limit, *, base, workdir, defer_hits=False):
    """List by recency, or score and account for only the returned hits."""
    if not entries:
        return []
    entries = sorted(reversed(entries), key=lambda e: e.updated_at or e.created_at, reverse=True)
    query = str(query or "").strip()
    limit = max(1, min(limit or 20, 200))
    if not query:
        result = entries[:limit]
        usage.attach(result, base)
        return result
    normalized = _normalized(query)
    tokens = _terms(normalized)
    if len(tokens) > 1:
        tokens.discard("项目")
    if not tokens:
        return []
    lexical_scores = _lexical_scores(entries, normalized, tokens)
    # Exact project fields have high coverage even when the prompt also
    # contains output instructions or data rows. Keep different values visible.
    query_subject = subject(query)
    fields = {}
    for entry in entries:
        rule = convention(entry.content) if plain_entry(entry) else None
        if not rule:
            continue
        if other_project(query_subject, rule):
            lexical_scores.pop(entry.id)
            continue
        rest = field_suffix(query_subject, rule)
        if rest is not None and (not rest or re.match(
            r"^(?:[?？,，。]|语言|的语言|统一|采用|使用|是|为|用|什么|哪|按|写|拼接|生成|输出|这次|本次|本轮|临时)", rest,
        )):
            fields[entry.id] = (rule.key, rule.value)
            lexical_scores[entry.id] = max(0.85, lexical_scores[entry.id])
        elif mentions_field(query_subject, rule):
            fields[entry.id] = (rule.key, rule.value)
            lexical_scores[entry.id] = max(0.65, lexical_scores[entry.id])
    entries = [item for item in entries if item.id in lexical_scores]
    if not entries:
        return []
    if not EmbeddingProvider.is_enabled(workdir):
        entries = [item for item in entries if lexical_scores[item.id]]
        if not entries:
            return []
    usage.attach(entries, base)
    scores, local = _similarities(entries, query, base, workdir)
    minimum = _option("TCODE_MEMORY_RECALL_MIN_SCORE", 0.30, 1)
    semantic_floor = max(0.0, EmbeddingProvider.minimum_similarity())
    days = _option("TCODE_MEMORY_DECAY_DAYS", 90, 36500)
    now = datetime.now(timezone.utc)
    results = []
    for item in entries:
        lexical = lexical_scores[item.id]
        similarity = scores.get(item.id, 0.0)
        similarity = max(0.0, min(1.0, similarity)) if math.isfinite(similarity) else 0.0
        # A local hash collision alone never qualifies. A configured model
        # may match a paraphrase that shares no words with the query.
        if local:
            relevance = lexical if lexical >= 0.85 else lexical * (1 + 0.08 * similarity)
        else:
            relevance = max(lexical, similarity if similarity >= semantic_floor else 0)
        if relevance <= 0 or relevance < minimum:
            continue
        weight = _weight(item, now, days, full_match=lexical >= 0.85)
        item.score = round(min(1.0, relevance * weight), 6)
        if item.score >= minimum:
            results.append(item)
    results.sort(key=lambda item: item.score, reverse=True)
    if fields and len(results) > limit:
        distinct, repeats, seen = [], [], set()
        for item in results:
            field = fields.get(item.id)
            if field and field in seen:
                repeats.append(item)
            else:
                distinct.append(item)
                seen.add(field)
        results = distinct + repeats
    selected = results[:limit]
    return selected if defer_hits else usage.record_hits(manager, base, workdir, selected)
