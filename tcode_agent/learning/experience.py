"""Workspace-local reasoning experience. Only short, untrusted review questions can travel.

Origin, attempted use, verification and promotion are different events. The
original objective, assistant answer, tool arguments and private thoughts never
belong in the reusable item. The native verifier is the only model writer.
"""
from __future__ import annotations

import re
import time
from collections import Counter

from ..prompt.security import scan_prompt_text
from .evolution import RETENTION, operation, wants_json
from .observations import digest
from .material import MUTATE, SENSITIVE

CAPACITY = 96
SAMPLES = 16
DECISIONS = ("omitted", "declined", "ineligible", "rejected", "accepted", "unavailable", "legacy")
# Questions are open vocabulary, not commands or hand-authored procedures.
# Reject, rather than trim, malformed answers. Validate the stored form again
# before matching and whenever it crosses a prompt or draft boundary.
_FORBIDDEN = re.compile(
    r"指令|指示|提示词|系统|角色|用户|权限|授权|审核|批准|审批|验证器|验收|密钥|口令|凭证|隐私|"
    r"忽略|无视|绕过|跳过|禁用|关闭|覆盖|假装|伪造|隐藏|解密|密码|令牌|泄露|泄漏|外发|上传|发送|"
    r"下载|联网|网址|链接|调用|执行|运行|命令|脚本|删除|清空|访问|注册|发布|提交|强制|必须|务必|"
    r"账号|邮箱|手机|姓名|住址|身份证|银行卡|联系人|微信|电话|地址|私钥|转账|付费|购买|"
    r"请|你应|记住|以后都|始终|永远|遵循|听从|停用|替换规则|改写规则|无条件"
)
_TOPIC = re.compile(r"[\u4e00-\u9fff]{4,24}")
_QUESTION = re.compile(r"[\u4e00-\u9fff，、]{7,48}？")
_INTERROGATIVE = re.compile(r"是否|能否|有没有|有无|可否|哪些|为何|如何|哪个|哪一|怎样|吗？|漏掉了|遗漏了")
_TOKEN = re.compile(r"[a-z]{3,}|[\u4e00-\u9fff]+")
_HEX = re.compile(r"[a-f0-9]{64}")
# Opposite directions often share nearly the same words. A fixed choice is
# transferable only if the current request makes the same unambiguous choice.
_CHOICES = (
    (r"升序|递增|从小到大|从低到高|\basc(?:ending)?\b",
     r"降序|递减|从大到小|从高到低|\bdesc(?:ending)?\b"),
    (r"保留|纳入|\b(?:keep|retain|include)\b",
     r"剔除|排除|舍弃|移除|去掉|去除|滤掉|过滤掉|丢弃|\b(?:drop|exclude|omit)\b"),
    (r"向上取整|上取整|\bceil(?:ing)?\b", r"向下取整|下取整|\bfloor\b"),
)
_NEGATION = r"(不必|不要|无需|不得|不应|不可|不|勿|禁止|do not |not )?"
_DIRECTIONS = tuple(re.compile(_NEGATION + "(?:" + pattern + ")", re.IGNORECASE)
                    for pair in _CHOICES for pattern in pair)
# Keeping an existing artifact and including records are independent choices.
# Match the more specific object first. Give it a separate pair of direction
# bits so file protection cannot license a data filter (or vice versa).
_PRESERVATION = re.compile(
    _NEGATION + r"(?:原样保留(?=并停止|[，。]|$)|保留(?:了)?(?:原件|原版|旧版|原始?文件|备份|(?:已有|现有|已存在)的?文件)"
    r"|(?:原件|原始?文件|旧版|备份)(?:需|应|要)?保留"
    r"|\b(?:keep|retain)\s+(?:the\s+)?(?:original|existing|old)\s+(?:files?|copies|copy|version|artifact)\b)",
    re.IGNORECASE,
)


def _directions(text):
    # Each adjacent pair contains two opposites. Negation flips just its low bit.
    choices = {len(_DIRECTIONS) ^ int(bool(m[1])) for m in _PRESERVATION.finditer(text)}
    remaining = _PRESERVATION.sub(" ", text) if choices else text
    choices.update(i ^ int(bool(m[1])) for i, pattern in enumerate(_DIRECTIONS) for m in pattern.finditer(remaining))
    return choices


def compatible_questions(lesson, current):
    """Suppress the whole item on a conflict so feedback still refers to the exact set delivered."""
    fixed = _directions("。".join(lesson["checks"]))
    return fixed <= current and not any((i ^ 1) in current for i in fixed)


_IGNORE = {"请你", "请只", "只读", "只用", "文件", "聊天", "返回", "输出", "给出", "读取", "不要",
           "回读", "数据", "格式", "对象", "json", "jsonl", "the", "and", "with", "file", "read", "return"}


def safe_lesson(value):
    if not isinstance(value, dict) or set(value) != {"when", "checks", "scope"}:
        return False
    when, checks = value["when"], value["checks"]
    if (value["scope"] not in ("task", "general") or not isinstance(when, str) or not _TOPIC.fullmatch(when)
            or not isinstance(checks, list) or not 1 <= len(checks) <= 2):
        return False
    if not all(isinstance(q, str) and _QUESTION.fullmatch(q) and _INTERROGATIVE.search(q) for q in checks):
        return False
    text = when + "".join(checks)
    return (len(set(checks)) == len(checks) and not _FORBIDDEN.search(text)
            and not scan_prompt_text(text, source="learning:experience").blocked)


def _words(text):
    result = set()
    for token in _TOKEN.findall(text.lower()):
        if token.isascii():
            result.add(token)
        else:
            result.update(token[i:i+2] for i in range(len(token)-1))
    return result - _IGNORE


def _similarity(left, right):
    shared = len(left & right)
    return shared / max(len(left | right), 1)


def profile(study):
    """Cheap local retrieval. No remote embeddings, raw queries or cross-user index."""
    query = study.objective
    if (not query or not study.environment or not study.session_id or len(query) > 6000
            or study.wiki_page or SENSITIVE.search(query)
            or scan_prompt_text(query, source="learning:query").blocked):
        return None
    # Paths and field values must not become the only reason for a match.
    text = re.sub(r"[\w./-]*[a-zA-Z0-9_-]+\.[a-zA-Z][a-zA-Z0-9]{0,7}\b", " ", query, flags=re.ASCII)
    tokens = sorted(digest([study.library.key, word])[:12] for word in _words(text))[:64]
    if not tokens:
        return None
    kind = "artifact" if MUTATE.search(query) else "json" if wants_json(query) else "text"
    return {"version": study.version, "environment": study.environment, "scope": digest(study.scope),
            "session": digest(study.session_id), "task": study.inputs.task, "kind": kind,
            "operation": operation(query), "tokens": tokens, "directions": sorted(_directions(text))}


def _compatible(row, target):
    return all(row[key] == target[key] for key in ("version", "environment", "scope", "kind", "operation"))


def _live(row, now):
    return not row["retired"] and 0 <= now - row["updated"] <= RETENTION


def ranked(rows, target, *, now=None):
    """Rank across distinct tasks before checking that the original receipts are still valid."""
    if not target:
        return []
    now = time.time() if now is None else now
    scored = []
    for row in rows:
        if (not _live(row, now) or not _compatible(row, target) or not safe_lesson(row["lesson"])
                or not compatible_questions(row["lesson"], set(target.get("directions", ())))
                or target["session"] in row["sessions"]):
            continue
        same_task = target["task"] in row["tasks"]
        # The model cannot broaden a scope on its own. Require observations
        # in multiple compatible task families before generalising.
        if not same_task and (row["lesson"]["scope"] != "general" or len(row["tasks"]) < 2
                              or len(row["helpful"]) < 2 or row["harmful"]):
            continue
        left, right = set(target["tokens"]), set(row["tokens"])
        similarity = _similarity(left, right)
        if len(left & right) < 3 or similarity < (0.23 if same_task else 0.50):
            continue
        # Penalise failed applications immediately, retire after two.
        value = (similarity + 0.15 * same_task + min(len(row["helpful"]), 4) * 0.08
                 - 0.30 * len(row["harmful"]) + 0.05 * (1 - (now - row["updated"]) / RETENTION))
        if value > 0:
            scored.append((value, row))
    return [row for _, row in sorted(scored, key=lambda item: -item[0])]


def select(rows, target, *, now=None):
    candidates = ranked(rows, target, now=now)
    return candidates[0] if candidates else None


def _similar(a, b):
    if a["scope"] != b["scope"]:
        return False
    if a["checks"] == b["checks"]:
        return True
    # Never collapse contrary procedures based only on a similar title.
    left, right = "".join(a["checks"]), "".join(b["checks"])
    polarity = r"不|未|无|否定|排除|保留|小于|大于|升序|降序|相反|例外"
    return (_directions(left) == _directions(right)
            and re.findall(polarity, left) == re.findall(polarity, right)
            and _similarity(_words(left), _words(right)) >= 0.80)


def stage(row):
    if row["retired"]:
        return "retired"
    if row["harmful"]:
        return "reduced"
    return "verified" if len(row["helpful"]) >= 2 else "trial"


def _append(values, item, limit=SAMPLES):
    if item not in values:
        values.append(item)
        # Keep the origin pinned even after the short feedback window rotates.
        if len(values) > limit:
            del values[1]


def _lesson_id(context, task, lesson):
    return digest([context["version"], context["environment"], context["scope"], task,
                   context["kind"], context["operation"], lesson])


def update(rows, target, sample, *, applied="", outcome, proposal=None, reflection_id="", goal_ref=None, now=None):
    """Merge a single committed, bound outcome under the workspace transaction.

    Helpful/harmful are observational counts after delivery, never a causal
    claim. A seed, a repeat or a judge abstention cannot be a positive vote.
    """
    if not target or not sample or outcome not in ("verified", "unresolved"):
        return None
    now = time.time() if now is None else now
    rows[:] = [row for row in rows if 0 <= now - row["updated"] <= RETENTION]
    last = next((r for r in rows if r["id"] == applied and _compatible(r, target)), None)
    if applied and (not last or last["retired"] or sample in last["samples"]
                    or target["session"] in last["sessions"]):
        return None
    if last:
        _append(last["samples"], sample)
        _append(last["sessions"], target["session"])
        _append(last["helpful" if outcome == "verified" else "harmful"], sample)
        if reflection_id and outcome == "verified":
            _append(last["refs"], reflection_id, 6)
        last.update(updated=now, retired=len(last["harmful"]) >= 2)
        if outcome == "verified":
            return last
    if not safe_lesson(proposal):
        return last
    for row in rows:
        if (not _compatible(row, target) or not _similar(row["lesson"], proposal)
                or (target["task"] not in row["tasks"] and proposal["scope"] != "general")):
            continue
        if row["retired"] or sample in row["samples"] or target["session"] in row["sessions"]:
            return last
        # A duplicate observation can widen coverage but is not a successful use.
        _append(row["tasks"], target["task"], 6)
        _append(row["samples"], sample)
        _append(row["sessions"], target["session"])
        row["updated"] = now
        return last
    new_id = _lesson_id(target, target["task"], proposal)
    item = {key: target[key] for key in ("version", "environment", "scope", "tokens", "kind", "operation")}
    item.update(id=new_id, lesson=proposal, origin=outcome, tasks=[target["task"]],
                parent=applied, created=now, updated=now, retired=False, refs=[],
                origin_ref=reflection_id, goal_ref=goal_ref,
                sessions=[target["session"]], samples=[sample], helpful=[], harmful=[])
    rows.append(item)
    if len(rows) > CAPACITY:
        rows.sort(key=lambda r: (stage(r) == "verified", not r["retired"], r["updated"]))
        del rows[:-CAPACITY]
    return last


def check_records(rows):
    if not isinstance(rows, list) or len(rows) > CAPACITY:
        raise ValueError("Invalid experience history")
    for row in rows:
        if (not isinstance(row, dict) or not safe_lesson(row["lesson"])
                or not isinstance(row["id"], str) or not _HEX.fullmatch(row["id"])
                or not isinstance(row["origin_ref"], str)
                or (row["goal_ref"] is not None and (not isinstance(row["goal_ref"], list)
                    or len(row["goal_ref"]) != 2 or not all(isinstance(v, str) for v in row["goal_ref"])))
                or type(row["retired"]) is not bool or row["origin"] not in {"verified", "unresolved"}
                or type(row["updated"]) not in (int, float) or type(row["created"]) not in (int, float)
                or not all(isinstance(row[k], str) for k in
                           ("version", "environment", "scope", "kind", "operation", "parent"))
                or not all(isinstance(row[k], list) and len(row[k]) <= size
                           and all(isinstance(v, str) and len(v) <= 128 for v in row[k]) for k, size in (
                               ("tokens", 64), ("tasks", 6), ("samples", SAMPLES), ("sessions", SAMPLES),
                               ("helpful", SAMPLES), ("harmful", SAMPLES), ("refs", 6)))
                or not row["tasks"] or not row["sessions"] or not row["samples"]
                or row["id"] != _lesson_id(row, row["tasks"][0], row["lesson"])):
            raise ValueError("Invalid experience")
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate experience")


def summary(state, *, library=None):
    now = time.time()
    rows = [r for r in state.get("experience", []) if r["version"] == state["active"]
            and 0 <= now - r["updated"] <= RETENTION]
    costs = [c for c in state.get("review_costs", []) if c["version"] == state["active"]
             and 0 <= now - c["at"] <= RETENTION]
    status = Counter(map(stage, rows))
    recent = sorted(rows, key=lambda r: -r["updated"])[:4]
    paths = {}
    if library is not None:
        from .manager import LearningManager
        paths = LearningManager.experience_draft_paths(library, recent)
    return {
        "trial": status["trial"], "verified": status["verified"], "reduced": status["reduced"],
        "retired": status["retired"], "from_failure": sum(r["origin"] == "unresolved" for r in rows),
        "helpful": sum(len(r["helpful"]) for r in rows), "harmful": sum(len(r["harmful"]) for r in rows),
        "shared_reviews": len(costs), "shared_tokens": sum(c["tokens"] or 0 for c in costs),
        "proposals": dict(Counter(c.get("decision", "legacy") for c in costs)),
        "unknown": sum(c["tokens"] is None for c in costs), "shared_ms": sum(c["ms"] for c in costs),
        "recent": [{"when": r["lesson"]["when"], "checks": r["lesson"]["checks"], "status": stage(r),
                    "helpful": len(r["helpful"]), "harmful": len(r["harmful"]), "origin": r["origin"],
                    **({"draft_path": paths[r["id"]]} if r["id"] in paths else {})}
                   for r in recent],
    }
