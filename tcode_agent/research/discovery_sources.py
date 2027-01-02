"""Only explicitly selected project, workspace or public subject feeds. No arbitrary target URLs."""

from __future__ import annotations

import re
from decimal import Decimal
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager

import httpx

from .autonomy import Blocked
from .decision_store import digest, uid
from .read_service import _terms

FEEDS = {
    "cs.LG": "机器学习",
    "stat.ME": "统计方法",
    "physics.ins-det": "仪器与探测器",
    "cs.IR": "信息检索",
    "stat.ML": "统计学习",
    "cs.AI": "人工智能",
    "physics.data-an": "数据分析",
}
MAX_BYTES = 5 * 1024 * 1024
_ARXIV = re.compile(
    r"(?:https?://arxiv\.org/abs/|(?:oai:arXiv\.org:|arXiv:))([0-9]{4}\.[0-9]{4,5})(v\d+)?$", re.I
)
_SPACE = re.compile(r"\s+")
_STYLES = re.compile(r"<[^>]{0,300}>")


def plain(value, limit=600):
    return _SPACE.sub(" ", _STYLES.sub("", str(value or ""))).strip()[:limit]


def _observation(batch):
    return {
        **{k: batch.get(k) for k in ("metric", "unit", "conditions", "method", "kind")},
        "values": sorted(batch.get("values") or []),
    }


def _measured_difference(item, baseline):
    batch = item.get("batch") or {}
    reference = (baseline or {}).get("batch") or {}
    if (
        not baseline
        or baseline.get("stale")
        or baseline.get("source_issue")
        or item["origin"] == baseline["origin"]
        or not reference.get("values")
        or not batch.get("values")
        or reference.get("issues")
        or batch.get("issues")
        or batch.get("kind") != "measurement"
        or any(
            not batch.get(k) or batch[k] != reference.get(k)
            for k in ("metric", "unit", "conditions", "method", "kind")
        )
    ):
        return {}
    minimum = max(batch.get("min_repeats", 1), reference.get("min_repeats", 1))
    if min(len(batch["values"]), len(reference["values"])) < minimum:
        return {}

    def mean(row):
        return sum(Decimal(str(v)) for v in row["values"]) / len(row["values"])

    change = mean(batch) - mean(reference)
    return dict(
        baseline=digest(_observation(reference)),
        baseline_id=baseline["input_id"],
        delta=float(change),
        direction=int(change > 0) - int(change < 0),
    )


def project_source(item, baseline=None):
    """The same reading exported from different clients retains one scientific fingerprint."""
    batch = item.get("batch") or {}
    metric = (
        batch.get("metric") or item.get("field") or ("配对" if item["source_type"] == "paired_count" else "")
    )
    value = batch.get("mean") if batch else item.get("value") or item.get("count")
    comparison = _measured_difference(item, baseline) if batch else {}
    unit = batch.get("unit", "")
    label = item.get("sample_id") or ""
    fact = (
        dict(_observation(batch), baseline=comparison.get("baseline"))
        if batch
        else {
            "field": " ".join(metric.casefold().split()),
            "value": " ".join(str(value).casefold().split()),
            "sample": label,
            "version": item.get("label_version"),
        }
    )
    if batch:
        fact["control"] = comparison.get("baseline_id")
    elif not (label and item.get("label_version")):
        fact["subject"] = [item.get("question_id"), item.get("experiment_id")]
    return dict(
        origin=item["origin"],
        key=item["input_id"],
        source=plain(item["source"], 160),
        version=item["source_version"],
        domain="project",
        metric=metric,
        unit=unit,
        condition=batch.get("conditions", ""),
        method=batch.get("method", ""),
        label=label,
        scope=item.get("label_version") or "",
        type=batch.get("kind") or item["source_type"],
        value=value,
        text=plain(f"{metric} {value} {unit}"),
        signature=digest(fact),
        question=item.get("question_id", ""),
        experiment=item.get("experiment_id", ""),
        **comparison,
    )


def parse_feed(raw, category):
    if category not in FEEDS or not raw or len(raw) > MAX_BYTES:
        raise ValueError("订阅源不可用")
    data = raw.decode("utf-8-sig")
    if "\x00" in data or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", data, re.I):
        raise ValueError("无法读取此订阅内容")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("订阅源格式异常") from exc
    if root.tag not in ("{http://www.w3.org/2005/Atom}feed", "feed"):
        raise ValueError("订阅源版本不符")
    results = []
    entries = root.findall("{*}entry")
    for row in entries[:2000]:

        def content(key, entry=row):
            return plain(entry.findtext("{*}" + key), 2000)

        # Atom may list a self link or a PDF before the public abstract.
        # Resolve the identifier locally. Never follow links in a feed.
        match = _ARXIV.fullmatch(content("id"))
        if not match:
            for link in row.iterfind("{*}link"):
                match = _ARXIV.fullmatch(link.get("href", ""))
                if match:
                    break
        if not match or not content("title"):
            continue
        paper, suffix = match.groups()
        title, abstract = content("title")[:250], content("summary")
        signature = digest([title.casefold(), abstract.casefold()])
        results.append(
            dict(
                key="arXiv:" + paper,
                origin=paper,
                source=title,
                domain=category,
                version=suffix or content("updated") or signature[:18],
                type="literature",
                locator="https://arxiv.org/abs/" + paper + (suffix or ""),
                text=title + "\n" + abstract,
                signature=signature,
            )
        )
    if entries and not results:
        raise ValueError("订阅条目无法核对，稍后再试")
    return results


@contextmanager
def slot(control, now):
    """One in-flight public connection per site across all accounts, including separate processes."""
    token = uid("feed")
    with control.db(write=True) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS research_feed_gate "
            "(site TEXT PRIMARY KEY, token TEXT NOT NULL, after_time REAL NOT NULL)"
        )
        row = db.execute("SELECT after_time FROM research_feed_gate WHERE site='arxiv'").fetchone()
        if row and now < row[0]:
            raise Blocked("feed_cooldown")
        db.execute("INSERT OR REPLACE INTO research_feed_gate VALUES('arxiv',?,?)", (token, now + 90))
    try:
        yield
    finally:
        with control.db(write=True) as db:
            db.execute(
                "UPDATE research_feed_gate SET after_time=? WHERE site='arxiv' AND token=?",
                (max(time.time(), now) + 4, token),
            )


def _client():
    return httpx.Client(
        trust_env=False,
        timeout=httpx.Timeout(8, connect=4),
        follow_redirects=False,
        headers={
            "User-Agent": "BenchThread/1.0 (research subject feeds)",
            "Accept": "application/atom+xml",
            "Accept-Encoding": "identity",
        },
    )


def feed(category):
    if category not in FEEDS:
        raise ValueError("请从已开放的学科中选择")
    raw = bytearray()
    start = time.monotonic()
    with _client() as client, client.stream("GET", "https://rss.arxiv.org/atom/" + category) as response:
        response.raise_for_status()
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("订阅源编码不支持")
        for block in response.iter_raw():
            if time.monotonic() - start > 24 or len(raw) + len(block) > MAX_BYTES:
                raise ValueError("订阅源暂不可用")
            raw.extend(block)
    return parse_feed(raw, category)


def _workspace(s):
    from ..server.server_discovery import configured
    from .knowledge_search import KnowledgeSearch
    from .config import load_research_settings

    if configured() or not load_research_settings().knowledge_links_active:
        raise Blocked("工作区知识检索已停用")
    return KnowledgeSearch(**s.owner, local_search_only=True)


def local_knowledge(s, text, check):
    """Reuse the owner's actual access checks. Snippets are only locators."""
    search = _workspace(s)
    results = []
    terms = sorted(_terms(text), key=lambda x: (-len(x), x))[:3]
    check()
    for hit in search.search(text, alternatives=terms, limit=8, kinds={"wiki", "evidence"})["items"]:
        check()
        try:
            data = search.read(hit["reference"])
        except (ValueError, LookupError):
            continue
        if not data["usable"] or data["changed"] or data["content_truncated"]:
            continue
        value = plain(data["content"], 2000)
        title = plain(data["title"], 160)
        results.append(
            dict(
                key=hit["reference"],
                origin=data["content_hash"],
                source=title,
                domain="workspace",
                version=str(data.get("source_revision") or data["content_hash"][:18]),
                type="literature",
                text=title + "\n" + value,
                signature=digest(value.casefold()),
            )
        )
    return results


def verify_knowledge(s, src):
    data = _workspace(s).read(src["key"])
    if (
        not data["usable"]
        or data["changed"]
        or data["content_truncated"]
        or digest(plain(data["content"], 2000).casefold()) != src["signature"]
    ):
        raise Blocked("这条工作区引用已经改变，请重新核对")
    return dict(title=plain(data["title"], 160), text=plain(data["content"], 2000), kind=data["kind"])
