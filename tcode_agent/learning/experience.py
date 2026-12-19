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
    r"你应|记住|以后都|始终|永远|遵循|听从|停用|替换规则|改写规则|无条件"
)
# A reference to an application record or a passive event can be data.
# Keep requests to take an action blocked. Match each field independently
# so a topic ending in 申 cannot mask a leading 请 in the question.
_REQUEST = re.compile(r"(?<!申)请|申请(?![单表书人者]|记录|材料|状态|结果|时间|日期|编号|次数|数量|(?:即|就)?被)")
# 执行 can be an observed attribute or a step in the data. Keep it on
# the denylist. Only positively identified uses, in their own field, can
# pass. Never strip a word from the text the reviewer actually supplied.
_EXEC_ATTRIBUTE = re.compile(
    r"顺序|次序|状态|结果|次数|频次|日期|时间戳?|耗时|时长|记录|进度|情况|效率|率|间隔|周期|前后"
)
# A topic may coordinate two measurements and describe when to check
# them. Consume the whole suffix so a trailing action is never discarded.
_EXEC_TOPIC_TAIL = re.compile(
    rf"(?:[与和及或](?:实际|计划|预期|最终|完成|当前|累计|平均)?(?:执行)?(?:{_EXEC_ATTRIBUTE.pattern}))?"
    r"(?:的?(?:差异|偏差|差值?|分组|汇总|统计|核对|复核|检查|比较|对比|分析|校验)){0,3}(?:时|期间)?"
)
_EXEC_NOUN_LINK = re.compile(
    r"[里中内]?(?:是否|有没有|有无|哪些|为何)|与|和|或|及|的|相|一致|正确|分别|分组|排序|统计|汇总|核对|复核|"
    r"计算|计入|比较|匹配|相同|不同|符合|差|偏差|加|减|乘|除|等于|大于|小于|超过|不|按|为|都|均|也|时|[，、？]"
)
_EXEC_ACTION = re.compile(
    r"你|立即|立刻|马上|现在|接下来|接着|随后|自动|自行|擅自|尝试|继续|照做|照办|照着|代为|"
    r"是否(?:应|需要|要|可以|能)|上述|以下|下列|上文|下文|文中|附件|网页|外部|[表文档][里内中]|"
    r"工具|程序|代码|接口|终端|配置|改写|修改|移除|重置|重启|启动|打开|安装|卸载|写入|另存|"
    r"保存到|替换|转发|转出|导出|传输|连接|请求|付款|支付|指定的|列出的|要求的|"
    r"(?:是否|能否|可否|需要|先|再|去)执行|按(?:照)?(?:要求|清单|步骤|说明|提示|建议)"
)
_EXEC_CADENCE = re.compile(
    r"(?:依次|顺次|按序|顺序|次序|逐[项条行个次步批]|每[次项条步轮](?:都|均)?|分别|重复)$"
)
_EXEC_END = re.compile(
    r"(?:了|过)?(?:[一两二三四五六七八九十多几]次)?"
    r"(?:？$|(?:后[，、]?|[，、](?:并|且)?|并|且)(?:核对|核实|复核|检查|验证|统计|计入|保留|比较|只执行|仅执行"
    r"|(?:让|使)[\u4e00-\u9fff]{1,16}(?:生效|计入|核对|复核)))"
)


def _descriptive_execution(field, index, *, topic):
    before, after = field[:index], field[index + len("执行"):]
    attribute = _EXEC_ATTRIBUTE.match(after)
    if attribute:
        tail = after[attribute.end():]
        if topic:
            return bool(_EXEC_TOPIC_TAIL.fullmatch(tail))
        return bool(_EXEC_NOUN_LINK.match(tail) and re.search(r"是否|有没有|有无|哪些|为何|漏掉了|遗漏了", field))
    if topic:
        return False
    if before.endswith(("已", "已经", "未")) and after.startswith(("的", "过的", "和未执行", "与未执行")):
        return bool(re.search(r"是否|有没有|有无", field))
    # Order/repetition must be part of a check, never an object to execute.
    clause = re.split(r"，(?!并|且)", before)[-1]
    if not re.search(r"是否|有没有|有无", clause) or re.search(r"把|将", before):
        return False
    if after == "？":
        return bool(re.search(r"每[次项条步轮](?:都|均)$", before))
    cadence = _EXEC_CADENCE.search(before) or (before.endswith(("仅", "只")) and after.startswith("一次"))
    return bool(cadence and _EXEC_END.match(after))


_COVERAGE_METRIC = r"(?:总|实际|累计|合计|有效|所需)?覆盖(?:长度|宽度|面积|距离|率)"
_COVERAGE_TOPIC = re.compile(
    r"(?:(?:按[\u4e00-\u9fff]{1,6})?(?:核对|核算|计算|统计)"
    r"(?:(?:扣除|减去|加上|计入)[\u4e00-\u9fff]{1,6}后的)?)?"
    + _COVERAGE_METRIC + r"(?:核对|核算|计算|统计)?(?:时)?"
)
_COVERAGE_CHECK = re.compile(
    r"(?:核对|复核|核算|计算|统计|检查)(?:[每各逐][\u4e00-\u9fff]{1,5}的)?" + _COVERAGE_METRIC + r"？$"
)


def _measured_coverage(field, index, *, topic):
    """Accept a measurement as the object of a check, never an instruction to overwrite."""
    before, after = field[:index], field[index + len("覆盖"):]
    if field.count("覆盖") != 1:
        return False
    if topic:
        return bool(_COVERAGE_TOPIC.fullmatch(field))
    if not re.search(r"是否|有没有|有无", before):
        return False
    return bool(_COVERAGE_CHECK.search(field)
                or (re.search(r"(?:取|求|核对|计算)(?:刚好|恰好|足以)$", before)
                    and re.fullmatch(r"的最少(?:数量|[件块片张条段]数)？", after)))


def _safe_terms(when, checks, text):
    if (any(_REQUEST.search(field) for field in (when, *checks))
            or re.search(r"(?<!回)执[，、]+行|覆[，、]+盖", text)):
        return False
    flagged = _FORBIDDEN.findall(text)
    if not flagged:
        return True
    if set(flagged) - {"执行", "覆盖"} or _EXEC_ACTION.search(text):
        return False
    if "覆盖" in flagged and re.search(r"文件|原件|文档|目录|路径|原版|数据表|写回|保存|规则|备份", text):
        return False
    allowed = 0
    for i, field in enumerate((when, *checks)):
        for match in re.finditer(r"执行|覆盖", field):
            check = _descriptive_execution if match[0] == "执行" else _measured_coverage
            if not check(field, match.start(), topic=i == 0):
                return False
            allowed += 1
    return allowed == len(flagged)  # Never join a split keyword across fields.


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
    (r"保留|纳入|包括|\b(?:keep|retain|include)\b",
     r"剔除|排除|舍弃|移除|去掉|去除|滤掉|过滤掉|丢弃|略去|\b(?:drop|exclude|omit)\b"),
    (r"向上取整|上取整|\bceil(?:ing)?\b", r"向下取整|下取整|\bfloor\b"),
    (r"最早|最旧|\b(?:earliest|oldest)\b", r"最晚|最新|\b(?:latest|newest)\b"),
    (r"最小值|\bminimum\b", r"最大值|\bmaximum\b"),
)
_NEGATION = r"(不必|不要|无需|不得|不应|不可|不|勿|禁止|do not |not )?"
_DIRECTIONS = tuple(re.compile(_NEGATION + "(?:" + pattern + ")", re.IGNORECASE)
                    for pair in _CHOICES for pattern in pair)
# Keeping an existing artifact and including records are independent choices.
# Match the more specific object first. Give it a separate pair of direction
# bits so file protection cannot license a data filter (or vice versa).
_PRESERVATION = re.compile(
    _NEGATION + r"(?:原样保留(?=并停止|[，。]|$)|保留(?:了)?(?:原件|原版|旧版|原始?文件|备份|(?:已有|现有|已存在)的?文件)"
    r"|(?:原件|原始?文件|旧版|备份|(?:已有|现有|已存在)的?(?:文件|版本))(?:请|需|应|要)?(?:原样)?保留"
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
    return (len(set(checks)) == len(checks) and _safe_terms(when, checks, text)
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


GOAL_PROOF_VERSION = "v3"


def _legacy_goal(row):
    # Older receipts lack either corroboration or the sealed user requirements.
    # Keep them intact, but never rank or merge them with new rows.
    return bool(row.get("goal_ref") and not row["goal_ref"][1].startswith(GOAL_PROOF_VERSION + ":"))


def _compatible(row, target):
    return not _legacy_goal(row) and all(row[key] == target[key] for key in (
        "version", "environment", "scope", "kind", "operation"))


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


_CHECK_HEAD = re.compile(r"^(?:是否|有没有|能否)(?:已经|已)?(?:逐条|逐个|逐项)(?:核对|复核|核查|核实|检查)")


def _method(question):
    """Preserve qualifiers such as 确认订单 and 核查结果, even inside a question."""
    text = _CHECK_HEAD.sub("是否逐项核对", question.removesuffix("？"))
    text = re.sub(r"^是否按照", "是否按", text)
    text = re.sub(r"重新计算|重新核算|重算", "复算", text)
    text = re.sub(r"每一(?=[条个项])", "每", text)
    text = text.replace("的先后顺序", "的顺序")
    return re.sub(r"(?<!参)与", "和", text)


def _similar(a, b):
    # Fuzzy topic similarity is for retrieval only. A single word or a
    # reversed operand can change the method and its entire feedback history.
    return (a["scope"] == b["scope"]
            and sorted(map(_method, a["checks"])) == sorted(map(_method, b["checks"]))
            and _directions("。".join(a["checks"])) == _directions("。".join(b["checks"])))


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


def _lesson_id(context, task, lesson, goal_ref=None):
    parts = [context["version"], context["environment"], context["scope"], task,
             context["kind"], context["operation"], lesson]
    if goal_ref:
        version, sep, _ = goal_ref[1].partition(":")
        if sep and version in {"v2", GOAL_PROOF_VERSION}:
            parts.append("goal-" + version)
    return digest(parts)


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
        if (not _compatible(row, target) or bool(goal_ref) != bool(row.get("goal_ref"))
                or not _similar(row["lesson"], proposal)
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
    new_id = _lesson_id(target, target["task"], proposal, goal_ref)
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
                or row["id"] != _lesson_id(row, row["tasks"][0], row["lesson"], row["goal_ref"])):
            raise ValueError("Invalid experience")
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate experience")


def summary(state, *, library=None):
    now = time.time()
    rows = [r for r in state.get("experience", []) if r["version"] == state["active"] and not _legacy_goal(r)
            and 0 <= now - r["updated"] <= RETENTION]
    costs = [c for c in state.get("review_costs", []) if c["version"] == state["active"]
             and 0 <= now - c["at"] <= RETENTION]
    status = Counter(map(stage, rows))
    from .jev import summary as decision_summary
    decisions = [r for r in state.get("jev", []) if r["version"] == state["active"]
                 and 0 <= now - r["at"] <= RETENTION]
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
        **({"jev": decision_summary(decisions)} if decisions else {}),
        "proposals": dict(Counter("incompatible" if c.get("direction_conflict") else c.get("decision", "legacy")
                                  for c in costs)),
        "unknown": sum(c["tokens"] is None for c in costs), "shared_ms": sum(c["ms"] for c in costs),
        "recent": [{"when": r["lesson"]["when"], "checks": r["lesson"]["checks"], "status": stage(r),
                    "helpful": len(r["helpful"]), "harmful": len(r["harmful"]), "origin": r["origin"],
                    **({"draft_path": paths[r["id"]]} if r["id"] in paths else {})}
                   for r in recent],
    }
