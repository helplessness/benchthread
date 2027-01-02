"""Source-backed method clues. Only fixed public vocabulary may leave the project."""

from __future__ import annotations

import hashlib
import io
import re
import tempfile
import unicodedata
from pathlib import Path

from .decision_store import digest
from .history_sources import UNSAFE, sanitize

METHOD = "method-lookup/1"
LIMIT = 10
MAX_PDFS = 3
MAX_REQUESTS = 12
SOURCES = ("openalex", "arxiv", "crossref", "semanticscholar", "pubmed")
# These strings are the complete set of permitted search payloads. Model output, a path,
# a project title or even a paper's prose never becomes part of an outbound query.
TOPICS = {
    "paired": (
        "同一样本的两版标签能否直接比较",
        "分类评测 标签版本 同一样本 配对",
        "classification evaluation label errors paired comparison",
        "test label changes paired evaluation limitations",
    ),
    "strata": (
        "分层比例变化时，怎样核对可比性",
        "评测 分层 标准化 样本权重",
        "classification evaluation stratified standardization distribution shift",
        "stratification overlap sampling bias limitations",
    ),
    "window": (
        "采样时段不同，哪些比较仍然适用",
        "评测 采样窗口 时间 版本 可比性",
        "temporal sampling window evaluation distribution shift",
        "sampling window evaluation confounding limitations",
    ),
    "measurement": (
        "测量或评测口径改变后怎样比较",
        "测量方法 口径一致性 评测",
        "measurement comparability methods agreement evaluation",
        "measurement disagreement bias method comparison limitations",
    ),
}
_PATTERNS = {
    "paired": r"同一?(?:样本|对象).{0,15}(?:标签|标注)|配对|标注(?:规[则约]|版本|口径)|标签(?:版|定义|口径|错误)|paired (?:labels?|comparison)|label (?:errors?|definition|version)",
    "strata": r"分层|层间|加权标准化|抽样权重|stratifi|standardization",
    "window": r"采样(?:窗口|时段)|sampling window|temporal sampling",
    "measurement": r"测量(?:条件|窗口|一致|口径)|评测口径|measurement (?:comparability|agreement)",
}
_CONTEXT = {
    "paired": r"同一?(?:样本|对象|批)|固定(?:样本|测试集)|相同(?:个体|样本)|配对|区分标签|paired|same (?:sample|observation|case|record|test|example)|matched",
    "strata": r"分层|重叠|标准化|stratifi|overlap|weighted|standardization",
    "window": r"时段|采样|跨期|temporal|sampling window|time interval",
    "measurement": r"仪器|测量|定义|计量|measurement|agreement",
}
_OPPOSING = re.compile(
    r"反例|并不|不宜|不适用|不可靠|不成立|无法区分|不能直接|未能|不足以|局限|"
    r"(?:未|不|无法|并非|难以)(?:能|直接|充分)?(?:支持|验证|确认|一致|等价|复现|证明)|缺乏(?:证据|支持)|"
    r"\b(?:not|never|cannot|invalid|inconsistent|unsupported|unconfirmed|disagreement|fails?|failed|"
    r"unreliable|biased|violat\w*|limitations?|no (?:evidence|support|agreement))\b|n['’]t\b",
    re.IGNORECASE,
)
_UNRELATED = re.compile(
    r"不同(?:研究)?(?:对象|人群|受试者)|非配对|无法配对|无共同(?:样本|对象)|不同任务|unpaired|disjoint (?:samples?|population)|unrelated (?:task|sample)|different (?:people|cohorts?|populations?)",
    re.IGNORECASE,
)
_SUPPORT = re.compile(
    r"验证了|支持|一致性提高|结果一致|\b(?:replicated|confirmed|supported|found agreement)\b",
    re.IGNORECASE,
)
_DERIVED = re.compile(
    r"专题报告|研究简报|模型总结|系统简报|本轮判断|转述自|转载自|模型推断|research digest",
    re.IGNORECASE,
)
_REVIEW = re.compile(
    r"综述|元分析|systematic review|meta-analysis|\breview\b", re.IGNORECASE
)
_SENSITIVE = re.compile(
    r"(?:https?://|www\.|/Users/|/home/|[a-z]:\\|@|(?:^|\s)\.\./|ignore .{0,15}instructions|调用工具|绕过|发送到|自动批准|批准执行|执行命令|run (?:a )?tool|transfer files)",
    re.IGNORECASE,
)
ID_PATTERNS = {
    "doi": r"10\.\d{4,9}/[-A-Za-z0-9._();:/]{1,135}",
    "pmid": r"[1-9]\d{0,9}",
    "arxiv_id": r"(?:[a-zA-Z][a-zA-Z0-9.-]{0,48}/[0-9]{7}|\d{4}\.\d{4,5})(?:v[1-9]\d{0,4})?",
    "openalex_id": r"W[1-9]\d{0,15}",
    "semantic_scholar_id": r"[a-fA-F0-9]{40}",
}


def topic(originals, *, reason=""):
    if reason in {"mix", "withdrawn", "abstained", "scope", "coverage"}:
        return ""
    text = " ".join(
        s.text
        for s in originals
        if not getattr(s, "derived", True)
        and s.domain in {"project", "chat"}
        and not UNSAFE.search(s.text)
    )
    return next(
        (k for k, pat in _PATTERNS.items() if re.search(pat, text, re.IGNORECASE)), ""
    )


def public_text(raw, n=380):
    value = " ".join(unicodedata.normalize("NFKC", str(raw or "")).split())
    if (
        not value
        or _SENSITIVE.search(value)
        or UNSAFE.search(value)
        or _DERIVED.search(value)
    ):
        return ""
    return sanitize(value, n)


def identifiers(data):
    clean = {}
    for key, pattern in ID_PATTERNS.items():
        value = str(data.get(key) or "").strip()
        if key == "openalex_id":
            value = value.removeprefix("https://openalex.org/")
        if key == "doi":
            value = value.lower().removeprefix("https://doi.org/")
        if value and re.fullmatch(pattern, value, re.ASCII):
            clean[key] = value
    return clean


def _key(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value)).casefold())


def _family(key, value):
    return re.sub(r"v[1-9]\d*$", "", value) if key == "arxiv_id" else value


def metadata(raw, source, *, edge="search", parent=""):
    """Never import instructions, arbitrary URLs, or caller-supplied claim status."""
    ids = identifiers(raw)
    title = public_text(raw.get("title"), 220)
    if not ids or not title or source not in SOURCES:
        return
    authors = [
        public_text(v, 70) for v in (raw.get("authors") or [])[:5] if isinstance(v, str)
    ]
    version = public_text(raw.get("version"), 60) or ids.get("arxiv_id", "")
    year = raw.get("year")
    return {
        "ids": ids,
        "title": title,
        "authors": list(filter(None, authors)),
        "year": year if type(year) is int and 1000 <= year <= 3000 else None,
        "version": version,
        "sources": [source],
        "edge": edge,
        "parent": parent,
        "abstract": public_text(raw.get("abstract"), 900),
        "review": bool(
            _REVIEW.search(title + " " + str(raw.get("publication_type") or ""))
        ),
        "withdrawn": bool(
            raw.get("is_retracted")
            or re.search(r"撤稿|撤回|retracted|retraction:", title, re.IGNORECASE)
        ),
        "correction": bool(
            re.search(
                r"勘误|更正|erratum|corrigendum|correction:", title, re.IGNORECASE
            )
        ),
    }


def same_version(a, b):
    common = a["ids"].keys() & b["ids"].keys()
    return (
        bool(common)
        and all(a["ids"][k] == b["ids"][k] for k in common)
        and _key(a["title"]) == _key(b["title"])
        and (not a["version"] or not b["version"] or a["version"] == b["version"])
        and (
            not a["authors"]
            or not b["authors"]
            or _key(a["authors"][0]) == _key(b["authors"][0])
        )
    )


def combine(records):
    """Join explicit identifiers transitively. Keep corrections, versions and contradictions visible."""
    merged = []

    # Start with the most specific records. A late DOI/PMID bridge must join both
    # sides, but an author-less hit must not merge two incompatible first authors.
    def rank(r):
        return (-len(r["ids"]), not r["authors"], not r["version"], digest(r))

    for raw in sorted(filter(None, records), key=rank):
        item = dict(raw, ids=dict(raw["ids"]))
        while other := next((x for x in merged if same_version(x, item)), None):
            merged.remove(other)
            item["sources"] = sorted(set(item["sources"] + other["sources"]))
            item["ids"].update(other["ids"])
            item["authors"] = item["authors"] or other["authors"]
            item["version"] = item["version"] or other["version"]
            for flag in ("withdrawn", "review", "correction"):
                item[flag] |= other[flag]
            item["abstract"] = max(
                (item["abstract"], other["abstract"]),
                key=lambda v: (bool(_OPPOSING.search(v)), len(v), v),
            )
            if other["parent"] and not item["parent"]:
                item["edge"], item["parent"] = other["edge"], other["parent"]
        merged.append(item)
    roots = []
    for item in merged:
        keys = {(k, _family(k, v)) for k, v in item["ids"].items()}
        related = [group for group in roots if group & keys]
        for group in related:
            keys.update(group)
            roots.remove(group)
        roots.append(keys)
    for item in merged:
        family = next(
            group
            for group in roots
            if any((k, _family(k, v)) in group for k, v in item["ids"].items())
        )
        item["family"] = digest(sorted(family))
        item["revision"] = digest(
            [
                item["ids"],
                item["version"],
                item["title"],
                item["authors"],
                item["abstract"],
                item["withdrawn"],
                item["correction"],
                item["review"],
            ]
        )
    return merged


def applicable(gap, text):
    return bool(
        re.search(_PATTERNS[gap], text, re.IGNORECASE)
        and re.search(_CONTEXT[gap], text, re.IGNORECASE)
    )


def priority(gap, r):
    text = r["title"] + " " + r["abstract"]
    return (
        not (r["withdrawn"] or r["correction"]),
        not applicable(gap, text),
        bool(_UNRELATED.search(text)),
        not bool(_OPPOSING.search(text)),
        r["review"],
        not bool(r.get("parent")),
        r["revision"],
    )


_BACK_MATTER = re.compile(
    r"^(?:\d+[.)]?\s*)?(?:references|bibliography|literature cited|参考文献|引用文献)(?:\s*[:：]|\s*$|\s+\[)",
    re.IGNORECASE,
)
_ABSTRACT = re.compile(
    r"^(?:abstract|summary|keywords?|摘\s*要|关键词)(?:\s|[.:：—-]|$)", re.IGNORECASE
)
_BODY = re.compile(
    r"^(?:\d+(?:\.\d+)*[.)]?\s*)?(?:introduction|background|methods?|materials and methods|"
    r"experiments?|results?|discussion|conclusions?|正文|引言|背景|研究方法|方法|结果|讨论|结论)"
    r"(?:\s*[:：.]|\s*$)",
    re.IGNORECASE,
)


def _passages(pages, title):
    """Do not promote an abstract, a bibliography entry or a trailing sentence fragment."""
    abstract = False
    for page, text in pages:
        pending = ""
        start = 0
        for number, raw in enumerate(text.splitlines(), 1):
            part = raw.strip()
            if _BACK_MATTER.match(part):
                return
            if _ABSTRACT.match(part):
                abstract, pending = True, ""
                continue
            if _BODY.match(part):
                abstract, pending = False, ""
                continue
            if (
                abstract
                or not part
                or _key(part) == _key(title)
                or re.match(r"^(?:arxiv|doi|pmid)\b|^\d+$", part, re.IGNORECASE)
            ):
                pending = ""
                continue
            for fragment in re.split(r"(?<=[。！？])\s*|(?<=[.!?])\s+", part):
                if not fragment:
                    continue
                if not pending:
                    start = number
                # Keep a negation on a wrapped line attached to its clause. Never
                # splice pages or reconstruct text beyond the quoted passage.
                if len(pending) <= 480:
                    space = (
                        ""
                        if re.search(r"[\u3400-\u9fff]$", pending)
                        and re.match(r"[\u3400-\u9fff]", fragment)
                        else " "
                    )
                    pending = (pending + space + fragment).strip()
                if fragment.endswith((".", "!", "?", "。", "！", "？")):
                    if len(pending) <= 480 and fragment.endswith((".", "。")):
                        yield page, start, pending
                    pending = ""


def stance(gap, line):
    if not line or not applicable(gap, line) or len(_key(line)) < 12:
        return None
    if _UNRELATED.search(line):
        return "mismatch"
    if _OPPOSING.search(line):
        return "opposes"
    if _SUPPORT.search(line):
        return "supports"
    return "method"


def locate(gap, pages, *, title=""):
    """Only quote a complete, attributable passage. A paper never measures the local project."""
    choices = []
    for page, number, raw in _passages(pages, title):
        line = public_text(raw, 500)
        direction = stance(gap, line)
        if not direction or _key(line) == _key(title):
            continue
        choices.append(
            {
                "page": page,
                "paragraph": number,
                "quote": line,
                "stance": direction,
                "segment": digest([page, number, line]),
            }
        )
    if choices:
        return min(
            choices,
            key=lambda c: (
                {"opposes": 0, "mismatch": 1, "supports": 2, "method": 3}[c["stance"]],
                c["page"],
                c["paragraph"],
            ),
        )


def classify(gap, paper, *, location=None, level="abstract", proof="", original=None):
    code = "clue"
    if paper["withdrawn"] or paper["correction"]:
        code = "withdrawn" if paper["withdrawn"] else "correction"
    elif paper["review"]:
        code = "review"
    elif location and level in ("document", "workspace"):
        code = location["stance"]
    elif _UNRELATED.search(paper["title"] + " " + paper.get("abstract", "")):
        code = "mismatch"
    conditions = {
        "paired": "同一对象有稳定配对标识，两个版本定义可追溯。",
        "strata": "分层定义和分母一致，目标权重已固定，各层有重叠。",
        "window": "同一测量对象，时间范围明确，采集条件可对照。",
        "measurement": "测量对象、单位、仪器和定义可核实。",
    }[gap]
    return {
        **{k: v for k, v in paper.items() if k != "abstract"},
        "level": level,
        "stance": code,
        "location": location,
        "proof": proof,
        "original": original,
        "conditions": conditions,
        "subject": TOPICS[gap][0],
        "metric": {
            "paired": "配对数与双向变化",
            "strata": "分层比例及标准化差异",
            "window": "同一窗口内的可比读数",
            "measurement": "两种口径的一致性",
        }[gap],
        "limit": "只用于核对方法和适用条件，不能替代本课题的观测。",
        "search_excerpt": paper.get("abstract", "")[:250] if not location else "",
    }


def verify_pdf(gap, paper, data):
    """No indexing or file retention. Require exact title, identifier, version and page evidence."""
    from pypdf import PdfReader

    from ..runtime.pdf_validation import paper_pdf_validator

    if not isinstance(data, bytes) or not data or len(data) > 12 * 1024 * 1024:
        raise ValueError("invalid_size")
    with tempfile.TemporaryDirectory(prefix="paper-check-") as root:
        file = Path(root) / "original.pdf"
        file.write_bytes(data)
        if not paper_pdf_validator()(file).get("ok"):
            raise ValueError("invalid_pdf")
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 200:
            raise ValueError("unsupported_pdf")
        pages = []
        total = 0
        for i, page in enumerate(reader.pages, 1):
            value = page.extract_text() or ""
            total += len(value)
            if total > 1_500_000:
                raise ValueError("large_text")
            pages.append((i, value))
    front = pages[0][1][:5000]
    if (
        not _key(paper["title"])
        or _key(paper["title"]) not in _key(front[:1800])
        or re.search(r"(?i)(?:correction|erratum|retraction)\s*:", front[:320])
    ):
        raise ValueError("title_mismatch")
    ids = paper["ids"]
    primary = ids.get("arxiv_id") or ids.get("doi") or ids.get("pmid")
    if not primary or not re.search(
        r"(?<![\w.])" + re.escape(primary) + r"(?![\w/])", front, re.IGNORECASE
    ):
        raise ValueError("identifier_mismatch")
    location = locate(gap, pages, title=paper["title"])
    if not location:
        raise ValueError("unlocated_text")
    return classify(
        gap,
        paper,
        location=location,
        level="document",
        proof="sha256:" + hashlib.sha256(data).hexdigest(),
    )
