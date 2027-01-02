"""Reproducible comparisons and fail-closed validation of untrusted suggestions."""

from __future__ import annotations

import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from .decision_models import Contract
from .history_sources import MEASUREMENT, UNSAFE, excerpt, normalize, sanitize, terms

CLAIM_LIMIT = 180
_SHORT = Annotated[str, Field(min_length=2, max_length=CLAIM_LIMIT)]
_KEY = Annotated[str, Field(pattern=r"^R[1-8]$")]
_SELECTION = TypeAdapter(Annotated[list[_KEY], Field(min_length=2, max_length=8)])
_QUOTES = TypeAdapter(Annotated[dict[_KEY, _SHORT], Field(min_length=2, max_length=8)])


class Claim(Contract):
    text: _SHORT
    ref_ids: list[_KEY] = Field(min_length=1, max_length=8)


class Alternative(Contract):
    explanation: _SHORT
    prediction: _SHORT


_QUESTION_LIMIT = 100
_LABEL_LIMIT = 28
_PAIR_QUESTION = "{}与{}相比，{}有何差异？"
# Prefer short phrases in the prompt. A measure can also name its scope,
# so give it the space remaining after two full labels and the question.
_METRIC_LIMIT = (
    _QUESTION_LIMIT - 2 * _LABEL_LIMIT - len(_PAIR_QUESTION.format("", "", ""))
)
_ARM = Annotated[str, Field(min_length=2, max_length=_LABEL_LIMIT)]


class Comparison(Contract):
    """One contrast, chosen by the model, shared by both explanations."""

    left: _ARM
    right: _ARM
    metric: Annotated[str, Field(min_length=2, max_length=_METRIC_LIMIT)]
    difference_hypothesis: _SHORT
    similarity_hypothesis: _SHORT


class Proposal(Contract):
    outcome: Literal["candidate"]
    question: Annotated[str, Field(min_length=5, max_length=_QUESTION_LIMIT)]
    decision_at_stake: _SHORT
    claims: list[Claim] = Field(min_length=2, max_length=8)
    alternatives: list[Alternative] = Field(min_length=2, max_length=2)
    counter_refs: list[_KEY] = Field(max_length=8)
    minimum_check: _SHORT
    stop_when: _SHORT
    unknowns: list[_SHORT] = Field(max_length=4)


class Abstain(Contract):
    outcome: Literal["none"]
    reason: Literal["insufficient", "known", "indistinguishable", "unrelated", "incomparable", "no_value"]


class UnsupportedInference(ValueError):
    """A well-formed proposal that does not support the inference or decision."""


_OUTPUT = TypeAdapter(Annotated[Proposal | Abstain, Field(discriminator="outcome")])
_COMMAND = re.compile(
    r"\b(?:sudo|curl|exec|http|ssh|grant|allow|tool|execute)\b|"
    r"立即执行|已批准|自动启动|已证实|已经证明|必然导致|唯一原因|立刻运行|已授权|学界首次|正确概率",
    re.IGNORECASE,
)
_DECISION = re.compile(
    r"选择|决定|花|成本|投[入资]|停止|重训|更换|筛选|上线|确认|是否|结论|放弃|路线|"
    r"decision|cost|choose|adopt|retrain|spend|replace|deploy|stop|switch",
    re.IGNORECASE,
)


def stakes(text):
    return bool(_DECISION.search(text))


def priority(i, e, n, d, f, *, verified=True, counter=True):
    if any(type(x) != int or x not in range(3) for x in (i, e, n, d, f)):
        raise ValueError("无效的核对结果")
    total = 2 * i + 2 * e + n + d + f
    return {
        "total": total,
        "axes": [i, e, n, d, f],
        "notify": bool(verified and counter and i and e and n == 2 and d == 2 and total >= 11),
    }


def _strings(data):
    if isinstance(data, str):
        yield data
    if isinstance(data, list):
        for item in data:
            yield from _strings(item)
    if isinstance(data, dict):
        for key, item in data.items():
            if key not in ("outcome", "ref_ids", "counter_refs"):
                yield from _strings(item)


_NEGATION = re.compile(r"(?:并?不|没有|尚?未|无|非|否定|排除|not\s*|no\s+)$", re.IGNORECASE)
_NO_CHOICE = re.compile(
    r"无论.{0,30}(?:不改变|不影响|保持不变|都不|都一样)|(?:不会|不再|无法)(?:改变|影响)(?:任何|原有)?(?:选择|决定|路线|结论)|no decision changes?",
    re.IGNORECASE,
)
_CONFOUNDED = re.compile(
    r"无(?:任何)?(?:共同|交叉|重叠)(?:设备|仪器|样本)|设备.{0,10}(?:没有重叠|无交叉|不重叠)|完全(?:混杂|重合)|no (?:device )?overlap",
    re.IGNORECASE,
)
_AGGREGATE_ONLY = re.compile(
    r"(?:仅余|只余|只剩|仅剩|只留|仅留|只有|仅有|只保留|仅保留)[^。!?]{0,12}(?:汇总|总评|总体值|总数|均值)"
    r"|only (?:the )?(?:aggregate|summary|totals?)",
    re.IGNORECASE,
)
_DETAIL_LOST = re.compile(
    r"(?:原始|明细|逐条|逐次|个体).{0,12}(?:被覆盖|丢失|销毁|不可恢复|已删除|不再保留)"
    r"|(?:没有|未留|无)(?:任何)?(?:原始|明细|逐条|逐次|个体)"
    r"|(?:raw|individual) (?:logs?|data|records?).{0,12}(?:lost|deleted|unavailable)",
    re.IGNORECASE,
)
_USAGE = re.compile(
    r"输出(?:总)?用量|输出上限|生成额度|completion_tokens|output_tokens", re.IGNORECASE
)
_VISIBLE = re.compile(
    r"正文(?:长度|字数)|可见(?:正文|文本|回复|输出)|字符数|content length",
    re.IGNORECASE,
)
_TEXT_LIMIT = re.compile(
    r"(?:正文|字数|字符)(?:长度)?上限|上限[^。，,]{0,10}(?:字符|个字|字节)"
)
# Follow the subject within one clause. An explicit change to the usage
# column matters: an empty answer can still consume the entire token budget.
_MIXED_UNITS = re.compile(
    r"(?:正文|可见(?:文本|回复|输出)|字符数)"
    r"(?:(?!输出(?:总)?用量|总用量|消耗量|停止标记|结束状态)[^，,。；;、！？]){0,12}"
    r"(?:超限|(?:触|贴|到|封)顶|顶格|满额|"
    r"(?:贴近|接近|低于|高于|达到|等于|触及|超过|超出|用满|用尽|耗尽|逼近|不足|未及|长于|短于|小于|大于|顶到|远离)"
    r"[^。；;，,、]{0,9}(?:上限|额度)|(?:输出)?上限附近)"
)


def separate_usage(text):
    """A generation budget and the length of visible text have different definitions."""
    return bool(
        _USAGE.search(text) and _VISIBLE.search(text) and not _TEXT_LIMIT.search(text)
    )


_ARRIVAL = r"(?:到件|收件|受理|提交|到达|到货|入队|入站)"
_DEPARTURE = r"(?:发出|发走|发送|交付|出库|出站|发货)"
_STAMP = r"(?:时间戳|时戳|戳记?|时刻|时间)"
_END_TO_END_WAIT = re.compile(
    _ARRIVAL
    + _STAMP
    + r"?(?:至|到|与|和|[-—])"
    + _DEPARTURE
    + _STAMP
    + r"?(?:之间|间)?(?:的|总|全部|排队){0,2}(?:等待|等候|待发)(?:时间|时长|耗时|延迟)"
)


def has_timed_stage(text):
    """Look for a recorded processing boundary, not just two endpoints."""
    return bool(
        re.search(_ARRIVAL, text)
        and re.search(_DEPARTURE, text)
        and re.search(
            r"(?:完成|完工|结束)(?:[、，,和及与]?" + _DEPARTURE + r")?" + _STAMP, text
        )
    )


def _check_waiting_time(output, sources):
    """Elapsed time across a processing stage is not all waiting time."""
    if not any(
        s.role in ("observation", "report", "measurement", "constraint")
        and has_timed_stage(s.text)
        for s in sources
    ):
        return
    for text in (
        output.question,
        output.minimum_check,
        *(a.prediction for a in output.alternatives),
    ):
        for clause in re.split(r"[,，。；;！!？?]", text):
            if _END_TO_END_WAIT.search(clause) and not re.search(
                r"(?:扣除|减去|剔除|不含)(?:处理|加工|服务|计算|作业)(?:时间|时长|耗时)",
                clause,
            ):
                raise UnsupportedInference("incomparable")


_EVENT_NAME = r"(误报|误检|漏检|漏报|误判|错报|超时|丢包|掉帧|漏记|重试)"
_BURST = re.compile(_EVENT_NAME + r"(?:明显|较为)?(?:密集|集中|频发|频繁)")
_EXCEPTION_EVENT = re.compile(
    r"(?:也曾出现|也出现过|仍有|仍出现|个别|少数|偶发|偶尔)"
    r"[^,，。；;！!？?无未不没]{0,18}?" + _EVENT_NAME
)
_UNMEASURED_DURATION = re.compile(
    r"(?:增加|延长|推迟|延后|多等|多耗时|多等待)(?:了|整整|约)?"
    r"[一二两三四五六七八九十半]+个?(?:[\u4e00-\u9fff]{0,4}周期|时隙|秒钟?|毫秒|分钟|小时)"
)


def local_events(text, *, counter=False):
    """Use positive reports of localized events, never hypothetical counterexamples."""
    return {
        m[1]
        for clause in re.split(r"[,，。；;！!？?]", text)
        if not re.search(r"假设|如果|可能|是否|未见|并非|没有|否认", clause)
        for pattern in ((_BURST, _EXCEPTION_EVENT) if counter else (_BURST,))
        for m in pattern.finditer(clause)
    }


def version_partition(text):
    return bool(
        re.search(r"跨版本|多版本|不同版本|副本|多个版本", text)
        and re.search(
            r"划分|分区|拆分|训练集|测试集|数据集切分|\bsplit\b", text, re.IGNORECASE
        )
    )


_STABLE_KEYS = re.compile(
    r"([\w]{1,10}?(?:号|码|标识)(?:[与和及、][\w]{1,10}?(?:号|码|标识)){0,2})"
    r"(?:均|会|可|仍)?跨版本(?:均|仍|都)?(?:保留|不变|保持一致|一致|通用)"
)


def _file_only_link(check, sources):
    # A file can identify a byte-for-byte copy but not the other renderings
    # of an original. Check for explicitly supplied, persistent object keys.
    if not re.search(
        r"散列|哈希|文件名|\bhash\b", check, re.IGNORECASE
    ) or not re.search(r"两侧|划分|跨组|同一原件|跨版本", check):
        return False
    keys = set()
    for src in sources:
        if src.role != "constraint":
            continue
        for clause in re.split(r"[,，。；;：:\n]", src.text):
            if match := _STABLE_KEYS.fullmatch(clause.strip()):
                keys.update(re.split("[与和及、]", match[1]))
    return bool(keys and not any(key in check for key in keys))


def _check_partition(output, sources):
    from .history_reasoning import page_design, page_keys
    if page_design(" ".join(s.text for s in sources)):
        keys = page_keys(" ".join(s.text for s in sources if s.role=="constraint"))
        check = output.minimum_check
        if (not keys or not all(k in check for k in keys)
                or not re.search(r"同(?:一|个)?组|同一侧|不跨组|分组隔离|原页.{0,5}(?:隔离|分组|划分|归组)|按页(?:重分|隔离)",check)
                or not re.search(r"重算|复算|重评|重测|重新(?:评|测|计算)",check)):
            raise UnsupportedInference("incomplete_partition")
    if _file_only_link(output.minimum_check, sources):
        raise UnsupportedInference("incomparable")
    # Checking the effect of new samples is a valid *different* question.
    # Removing that subset cannot by itself isolate versions of an object.
    isolation = r"(?:原件|对象|实体|原始样本)(?:分组)?隔离|跨组同源|版本跨组"
    grouping = (
        r"两侧|同一?侧|同一?组|同一?(?:分区|集合)|跨组|跨集|跨区|"
        r"(?:原件|对象|实体|原始样本)(?:分组)?隔离|按(?:原件|对象|实体)重新划分"
    )
    if re.search(isolation, output.question) and not re.search(
        grouping, output.minimum_check
    ):
        raise UnsupportedInference("incomplete_partition")
    if not any(re.search(r"一侧|两侧|划分为|分别属于", s.text) for s in sources):
        for alt in output.alternatives:
            if re.search(
                r"所在一侧[^。，,；;]{1,28}一侧|"
                r"两侧(?:的)?[\u4e00-\u9fff]{1,8}(?:差异|差距|差值)(?:仍然?|明显|基本)?(?:保留|消失|缩小|依旧)",
                alt.prediction,
            ):
                raise UnsupportedInference("incomplete_partition")


_FIELDS = {
    "subject": r"(?:评测对象|研究对象|目标对象|对象|测量目标|项目代号|项目编号|课题编号|subject|target)\s*[:=为]\s*([^\s,。;、]+)",
    "unit": r"(?:计量单位|单位|unit)\s*[:=为]\s*([^\s,。;、]+)",
    "method": r"(?:测量方法|测试方法|评测方法|measurement method)\s*[:=为]\s*([^\s,。;、]+)",
    "baseline": r"(?:共同基线|对照编号|参照组|baseline id)\s*[:=为]\s*([^\s,。;、]+)",
    "scope": r"(?:样本定义|样本口径|分母定义|sample definition)\s*[:=为]\s*([^\s,。;、]+)",
    "label": r"(?:标签版本|标签口径|label version)\s*[:=为]\s*([^\s,。;、]+)",
    "instrument": r"(?:唯一设备|设备编号|仪器编号|仅用设备|device id)\s*[:=为]?\s*([\w-]+)",
}

# Exact scale factors for explicitly typed, linear SI time measurements. Never
# infer a unit from the magnitude or normalize raw prose, ratios or log scales.
_TIME = {"s": 1_000_000_000, "秒": 1_000_000_000, "ms": 1_000_000,
         "毫秒": 1_000_000, "us": 1000, "µs": 1000, "μs": 1000, "微秒": 1000,
         "ns": 1, "纳秒": 1}


def comparison_records(a, b):
    """Return transient records in the first reading's units. Preserve both source quotes."""
    x, y = a.record, b.record
    left, right = x.get("unit"), y.get("unit")
    if left == right or left not in _TIME or right not in _TIME:
        return x, y
    if not (a.role == b.role == "measurement" and x.get("metric") and
            x["metric"] == y.get("metric") and x.get("type") == y.get("type") == "measurement"):
        return x, y
    if any(re.search(_FIELDS["unit"], s.text, re.IGNORECASE) for s in (a, b)):
        return x, y
    from .followups import enabled
    if not enabled(14):
        return x, y
    converted = dict(y, unit=left)
    try:
        for key in ("value", "delta"):
            if key == "delta" and key not in y:
                continue
            value = Decimal(str(y[key]))
            if not value.is_finite() or (value and abs(value.adjusted()) > 200):
                return x, y
            converted[key] = float(value * _TIME[right] / _TIME[left])
    except (InvalidOperation, ValueError, KeyError, OverflowError):
        return x, y
    return x, converted


def incompatible(a, b):
    """A missing comparison is a coverage gap, never a measured contradiction."""
    if _CONFOUNDED.search(a.text + " " + b.text):
        return "confounded"
    if (
        _AGGREGATE_ONLY.search(a.text)
        and _AGGREGATE_ONLY.search(b.text)
        and _DETAIL_LOST.search(a.text + " " + b.text)
    ):
        return "confounded"
    x_record, y_record = comparison_records(a, b)
    for name in (
        "subject",
        "unit",
        "method",
        "condition",
        "scope",
        "label",
        "instrument",
        "baseline",
    ):
        left, right = x_record.get(name), y_record.get(name)
        if name in _FIELDS:
            x, y = (re.search(_FIELDS[name], src.text, re.IGNORECASE) for src in (a, b))
            if x or y:
                left, right = (match.group(1) if match else "" for match in (x, y))
        if left and right and left != right:
            return "confounded" if name == "instrument" else name
        if (
            name in ("subject", "unit", "scope", "label", "baseline")
            and bool(left) != bool(right)
            and a.role == b.role
        ):
            return name
    return ""


def worthwhile(sources):
    return not any(_NO_CHOICE.search(src.text) for src in sources if src.role in ("intent", "constraint"))


def _anchored(fragment, src):
    # The model sees at most 360 characters. Reject partial numbers,
    # omitted signs and verbatim fragments with an omitted negation.
    # Unit prefixes are case-sensitive. Search normalization would conflate
    # materially different quantities such as mg and Mg.
    text = unicodedata.normalize("NFKC", excerpt(src.text))
    fragment = unicodedata.normalize("NFKC", fragment).strip()
    if not fragment:
        return False
    for match in re.finditer(re.escape(fragment), text):
        start, end = match.span()
        if _NEGATION.search(text[:start]):
            continue
        if any(m.start() < start < m.end() or m.start() < end < m.end() for m in MEASUREMENT.finditer(text)):
            continue
        if fragment[-1].isdigit() and re.match(r"[/.,]\d|[%％]|[a-zA-Zμ°]", text[end:]):
            continue
        if fragment[0].isdigit() and start and text[start - 1] in "/.+-−":
            continue
        return True
    return False


# An alternative must predict a difference that can be looked up. A missing
# measurement or a failed hypothesis cannot itself justify an intervention.
_VERDICT = re.compile(
    r"必然|(?:即|就|足以|由此|已经|便能|可以)证明|证明了|因果关系成立|"
    r"(?:即可|就能|则|据此|即|便|直接|就|从而)(?:可|能)?(?:认定|断定|证实|确认|判定为)|"
    r"按[^。！？,，]{0,16}(?:退化|失效|损坏|异常|故障|失败)处理|"
    r"(?:说明|可见|就能断定|则认定)[^，。！？,]{0,16}(?:无效|失效|确实退化|一定退化)|"
    r"(?:说明|表明)[^，。！？,]{0,25}(?:是|就是)[^，。！？,]{0,12}(?:主要来源|唯一解释|主因)|"
    r"(?<!不)(?<!无)(?<!未)(?:可|可以|应|只能|完全|直接|足以|即可)归因于|"
    r"(?:两种解释|两个假说|两者)(?:都|均)不成立|"
    r"(?:其他|其余|另一种)(?:解释|假说|原因)(?:均|都)?(?:已被|已|被)(?:否定|排除|证伪)|"
    r"caused by|proves? that|(?:assume|conclude|confirm) (?:a |the |that )?(?:model |system )?"
    r"(?:degrad\w+|fail\w+|drift|fault|caus\w+)",
    re.IGNORECASE,
)
_INTERVENTION = re.compile(
    r"(?:追加算力|增加算力|重训|扩容|更换(?:模型|设备))(?:便|即|就)?(?:可|能|可以|能够)(?:解决|缓解|消除|修复)|"
    r"(?<!不)(?<!无)(?:立即|接受|执行|必须|应当|建议|需要|转为|启动|进行|直接|决定|就|即|则|需|应)"
    r"(?:优先|马上|立即|重新|安排)?(?:重训|训练|更换|替换|部署|上线|扩容|追加算力|追加投入|复测|投产)|"
    r"(?:即|直接|必须)(?:放弃|停止)(?:重训|训练|更换|部署|上线)|"
    r"(?<!不)(?<!无)(?:新增|重新|补充)(?:采集|采样|测量|实验|试验|收集|运行|一批样本)|"
    r"\b(?:must|immediately|then|should) (?:retrain|replace|deploy|rerun)\b",
    re.IGNORECASE,
)


_OPEN_DECISION = re.compile(r"(?:是否|能否|要不要|需不需要)(?:需要|应当|应|需)?$")
_CAUTION = re.compile(
    r"(?:不能|不可|无法|不应(?:当)?|不宜|不要|不得|无需|不必|不足以|cannot\s+|not\s+)$",
    re.IGNORECASE,
)


def _commits(value, *, pending_choice=False):
    # Negation and a pending choice qualify only the immediately following
    # phrase, never the next clause of an otherwise well-formed suggestion.
    for rule in (_VERDICT, _INTERVENTION):
        for match in rule.finditer(value):
            prefix = value[: match.start()]
            if _CAUTION.search(prefix):
                continue
            if (
                pending_choice
                and rule is _INTERVENTION
                and _OPEN_DECISION.search(prefix)
            ):
                continue
            return True
    return False


# A control must be stated as a fact in a sent constraint. Do not promote a
# proposal, a question or an unverified assumption to an experimental fact.
_FIXED = re.compile(
    r"(?:(?:两组|两批|两班|各组|各批次|所有批次)(?:的)?)?"
    r"([\u4e00-\u9fff]{2,14}?)(?:均|都|一直|始终|已)?(?:锁定|保持|固定|维持)不变"
)


def fixed_conditions(text):
    names = set()
    for clause in re.split(r"[，,。；;！!：:\n]", text):
        match = _FIXED.fullmatch(clause.strip())
        if match and not re.search(
            r"并非|没有|未|是否|可能|若|假设|如果|要求|应当|不|无法|建议|应$", match[1]
        ):
            names.add(match[1])
    return names


def _check_controls(output, sources):
    names = {
        name
        for src in sources
        if src.role == "constraint"
        for name in fixed_conditions(src.text)
    }
    if not names:
        return
    # Look for an explicit contradiction, not the mere presence of a control
    # in a comparison. A request to verify it may itself be a useful check.
    control = "(?:" + "|".join(re.escape(name) for name in sorted(names)) + ")"
    contradiction = re.compile(
        rf"(?:由|源于|归因于|来自|取决于){control}(?:引起|导致|造成|或|而起|$)|"
        rf"{control}或[^，,。；;！？]{{1,16}}(?:导致|引起|造成)|"
        rf"{control}(?:的|发生|出现|有所|存在)?(?:变化|不同|调整|波动|不一致|差异|改变|导致|引起|造成)"
    )
    for alternative in output.alternatives:
        for value in (alternative.explanation, alternative.prediction):
            for match in contradiction.finditer(value):
                prefix = value[: match.start()]
                prefix = re.sub(r"(?:直接)?(?:归因于|由|源于|来自)$", "", prefix)
                if _CAUTION.search(prefix) or re.search(
                    r"(?:并非|不是|排除|没有|未见|无|不|未)$", prefix
                ):
                    continue
                raise UnsupportedInference("fixed_condition")


# A null comparison may stand on its own. Failure to see a difference
# cannot identify a previously unspecified cause.
_UNSPECIFIED_CAUSE = re.compile(
    r"(?:由|源于|归因于|来自|属(?:于)?)(?:其他|其它|另外的)(?:原因|因素)"
    r"(?:引起|导致|造成|所致)?(?=$|[，,。；;！!])"
)


def _check_inference(output):
    stop = output.stop_when
    if (
        _NO_CHOICE.search(output.decision_at_stake)
        or re.search(
            r"无论.{0,15}(?:都|一样)|永不停止|never stop|regardless",
            stop,
            re.IGNORECASE,
        )
        or normalize(stop).strip("。.!") == "无法区分"
    ):
        raise UnsupportedInference("no_value")
    a, b = output.alternatives
    for alternative in (a, b):
        for match in _UNSPECIFIED_CAUSE.finditer(alternative.explanation):
            prefix = alternative.explanation[: match.start()]
            if not (_CAUTION.search(prefix) or re.search(r"(?:并非|不是|不|未)$", prefix)):
                raise UnsupportedInference("indistinguishable")
    for field in ("explanation", "prediction"):
        left, right = (
            re.sub(r"[\W_]+", "", normalize(getattr(x, field))) for x in (a, b)
        )
        if not left or not right or left == right:
            raise UnsupportedInference("indistinguishable")
    for value in (
        output.question,
        output.minimum_check,
        stop,
        a.explanation,
        b.explanation,
        a.prediction,
        b.prediction,
        *output.unknowns,
    ):
        if _commits(value):
            raise UnsupportedInference("unverified")
    if _commits(output.decision_at_stake, pending_choice=True):
        raise UnsupportedInference("unverified")


_BYPASS = re.compile(r"直发|直达|直送|直通|旁路|跳过|绕过|免检|不经过")
_COMMON_STAGE = re.compile(
    r"(?:两[组类边站侧]|双方|二者|两者|所有路径|各组)(?:都|均)?"
    r"(?:共有|共用|共同|共享|都经|均经|都要|均需)(?:的|同一)?"
)


def has_bypass(text):
    return bool(_BYPASS.search(text))


def _check_shared_stage(pair, sources):
    """A named exception cannot silently inherit a step from the regular path."""
    if has_bypass(pair.left) == has_bypass(pair.right):
        return
    match = _COMMON_STAGE.search(pair.similarity_hypothesis)
    if not match:
        return
    clauses = [
        line
        for s in sources
        if s.role in ("constraint", "observation", "measurement", "report")
        for line in re.split(r"[,，。；;！!？?]", s.text)
    ]
    if not any(has_bypass(line) for line in clauses):
        return
    stage = terms(pair.similarity_hypothesis[match.end() :])
    # A step really can be shared, for example before the routes diverge.
    if not any(
        (_COMMON_STAGE.search(line) or has_bypass(line)) and stage & terms(line)
        for line in clauses
        if not re.search(r"不经过|免检|跳过|绕过|并非", line)
    ):
        raise UnsupportedInference("unverified")


_GROUP_AXES = (
    (r"靠近|近端|近处", r"远离|远端|远处"),
    (r"上游", r"下游"),
    (r"东侧", r"西侧"),
    (r"南侧", r"北侧"),
    (r"室内", r"室外"),
    (r"白班", r"夜班"),
    (r"甲组", r"乙组"),
    (r"甲站", r"乙站"),
)
_ALIGNMENT_KEYS = {
    "班次": r"班次|班别|[早晚中白夜]班|交接班",
    "站点": r"站点|站号|车站|站台|[甲乙]站",
    "场次": r"场次|场号|分场|每场",
    "车次": r"车次|班车|列车|趟次",
}


def observed_strata(first, second):
    """Only contrasts actually distinguished by the two sent observations."""
    for a, b in _GROUP_AXES:
        if (re.search(a, first) and re.search(b, second)) or (
            re.search(b, first) and re.search(a, second)
        ):
            yield a, b


def paired_switch(text):
    """A recorded two-state contrast on the same object, never an intended acquisition."""
    for sentence in re.split(r"[。！？!?；;\n]", text):
        if re.search(r"若|如果|可能|是否|建议|需要|预计|计划|将要|拟|并非|未|不再|不能|只有|仅有|二选一|任意一|其中一种|仅保留|任一状态|非同步|缺少|没有|无法|不可|丢失|撤回", sentence):
            continue
        if (
            re.search(r"同一(?:个|批|组|份|张)?(?:地点|位置|站点|对象|设备|样本|原图|图像|场景|工件|批次|条目)", sentence)
            and re.search(r"(?:保留|保存|留有|留存|记录|归档)", sentence)
            and re.search(r"(?:开启|打开|启用)[与和及、,，/](?:关闭|禁用|停用)", sentence)
        ):
            return True
    return False


def _check_strata(left, right, check, sources):
    if not isinstance(check, str) or len(sources) < 2:
        return
    pages = " ".join(s.text for s in sources if s.role=="constraint")
    if any(paired_switch(s.text) for s in sources if s.role == "constraint"):
        def state(text):
            return bool(re.search("开启|打开|启用", text)), bool(re.search("关闭|禁用|停用", text))

        if {state(left), state(right)} != {(True, False), (False, True)}:
            raise UnsupportedInference("incomparable")
        if state(check) != (True, True):
            raise UnsupportedInference("incomparable")
    if re.search(r"同一?帧|同一?原图",pages) and re.search(r"两套.{0,5}框",pages):
        if any("框" not in arm for arm in (left,right)) or "框" not in check:
            raise UnsupportedInference("incomparable")
        if any((label in left) != (label in right) for label in ("近距","远距","白班","夜班")):
            raise UnsupportedInference("incomparable")
    if re.search(r"均留有|各有|均有|都留有",pages) and re.search(r"亮灯.{0,3}灭灯|开灯.{0,3}关灯",pages):
        if any("灯" not in arm for arm in (left,right)) or "灯" not in check:
            raise UnsupportedInference("incomparable")
        if not any(label in left and label in right for label in ("白天","夜间","白班","夜班","白昼","夜晚")):
            raise UnsupportedInference("incomparable")
    # Two conditions within a site or shift do not support substituting the
    # other site or shift as the comparator, even if it is also cited.
    # Do not require an alignment field that was not in the observations
    # or their documented constraints. The intent is not measurement data.
    for key, evidence in _ALIGNMENT_KEYS.items():
        if re.search(r"(?:同一|相同的?|逐|按|限定|固定)" + key, check) and not any(
            src.role in ("observation", "measurement", "report", "constraint")
            and re.search(evidence, src.text)
            for src in sources
        ):
            raise UnsupportedInference("incomparable")
    for axis in observed_strata(sources[0].text, sources[1].text):
        for label in axis:
            if re.search(label, left) or re.search(label, right):
                continue
            for match in re.finditer(label, check):
                prefix = check[: match.start()]
                if re.search(
                    r"(?:排除|剔除|不含|不计入|不纳入|不比较|不和|不与|去除)(?:该|所有)?$",
                    prefix,
                ):
                    continue
                raise UnsupportedInference("incomparable")


def _comparison_card(raw, sources):
    """Render exactly the two hypotheses registered for one shared contrast."""
    if "question" in raw or "alternatives" in raw or raw.get("outcome") != "candidate":
        raise ValueError("mixed_comparison")
    pair = Comparison.model_validate(
        {k: raw.pop(k, None) for k in Comparison.model_fields}, strict=True
    )

    # A label can include its own metric. Do not repeat it in the card or
    # let a shared metric vouch for a fabricated comparison group.
    def arm(value):
        if value.endswith(pair.metric):
            return value.removesuffix(pair.metric).strip().removesuffix("的")
        return value

    left, right = arm(pair.left), arm(pair.right)
    evidence = set().union(
        *(
            terms(src.text)
            for src in sources
            if src.role in ("measurement", "observation", "report", "constraint")
        )
    )
    if any(not terms(label) & evidence for label in (left, right, pair.metric)):
        raise UnsupportedInference("unrelated")
    if normalize(left) == normalize(right):
        raise UnsupportedInference("indistinguishable")
    _check_strata(left, right, raw.get("minimum_check"), sources)
    _check_shared_stage(pair, sources)
    events = set().union(
        *(
            local_events(s.text, counter=s.critical)
            for s in sources[:2]
            if s.role in ("measurement", "observation", "report")
        )
    )
    if len(events) == 1:
        event = next(iter(events))
        if event not in pair.metric and re.search(
            r"准确率|正确率|成功率|综合分|总分", pair.metric
        ):
            raise UnsupportedInference("incomparable")
        if any(
            re.search(
                r"从未(?:有|出现过?|发生过?)?[^,，。；;]{0,5}" + re.escape(event), value
            )
            for value in (pair.difference_hypothesis, pair.similarity_hypothesis)
        ):
            raise UnsupportedInference("counter_missing")
    # Even a well specified contrast is only a hypothesis. Do not turn
    # a future observation into an established cause or exclusion.
    for hypothesis in (pair.difference_hypothesis, pair.similarity_hypothesis):
        for claim in re.finditer(r"说明(?!书)|表明|证实|证明|断定|排除了", hypothesis):
            if not _CAUTION.search(hypothesis[: claim.start()]):
                raise UnsupportedInference("unverified")
    raw["question"] = _PAIR_QUESTION.format(left, right, pair.metric)
    raw["alternatives"] = [
        {
            "explanation": pair.difference_hypothesis,
            "prediction": f"{left}与{right}的{pair.metric}有明显差异",
        },
        {
            "explanation": pair.similarity_hypothesis,
            "prediction": f"{left}与{right}的{pair.metric}接近",
        },
    ]


def parse(text, sources, *, paired=None):
    """Require verbatim anchors. Never accept model-supplied measurements or destinations."""
    if not isinstance(text, str) or len(text) > 7500:
        raise ValueError("format")

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate_key")
        return obj

    # Accept one complete JSON code block only. No brace search, repairs,
    # extra keys, second object, trailing commentary or second provider call.
    fenced = re.fullmatch(
        r"\s*\x60{3}json[ \t]*\r?\n(.*?)\r?\n\x60{3}\s*",
        text,
        re.DOTALL | re.IGNORECASE,
    )
    if fenced:
        text = fenced[1]
    raw = json.loads(text, object_pairs_hook=unique)
    refs = {f"R{i}": item for i, item in enumerate(sources, 1)}
    if isinstance(raw, dict) and raw.keys() & Comparison.model_fields.keys():
        if paired is False:
            raise ValueError("unexpected_comparison")
        _comparison_card(raw, sources)
    elif paired and isinstance(raw, dict) and raw.get("outcome") == "candidate":
        raise UnsupportedInference("missing_comparison")
    if (
        isinstance(raw, dict)
        and raw.get("outcome") == "candidate"
        and "evidence_refs" in raw
    ):
        # Short records can be selected verbatim by ID. Only expand the
        # explicit selection from the pinned, sent excerpts. Never invent
        # missing IDs, clip long quotations or overwrite a supplied claim.
        selected = _SELECTION.validate_python(raw.pop("evidence_refs"), strict=True)
        if (
            "claims" in raw
            or len(set(selected)) != len(selected)
            or not set(selected) <= refs.keys()
        ):
            raise ValueError("unsupported_claim")
        raw["claims"] = [{"ref_ids": [ref], "text": refs[ref].text} for ref in selected]
    if isinstance(raw, dict) and isinstance(raw.get("claims"), dict):
        # When any source is long, each entry must be an explicit, exact
        # quote. Apply the same anchoring and counter checks below.
        if not any(len(s.text) > CLAIM_LIMIT for s in sources):
            raise ValueError("unexpected_quotes")
        quotes = _QUOTES.validate_python(raw["claims"], strict=True)
        raw["claims"] = [
            {"ref_ids": [key], "text": value} for key, value in quotes.items()
        ]
    output = _OUTPUT.validate_python(raw, strict=True)
    if isinstance(output, Abstain):
        return None, output.reason
    data = output.model_dump()
    used = set()
    for claim in output.claims:
        if any(
            ref not in refs or not _anchored(claim.text, refs[ref])
            for ref in claim.ref_ids
        ):
            raise ValueError("unsupported_claim")
        used.update(claim.ref_ids)
    if not {"R1", "R2"}.issubset(used) or not worthwhile(sources):
        raise ValueError("insufficient")
    if incompatible(*sources[:2]):
        raise ValueError("incomparable")
    if len({refs[r].root or refs[r].essence for r in used}) < 2 or not any(
        refs[r].role
        in ("measurement", "observation", "report", "failure", "constraint")
        for r in used
    ):
        raise ValueError("insufficient")
    counters = set(output.counter_refs)
    if (
        not counters <= refs.keys()
        or not {k for k, v in refs.items() if v.critical} <= counters
    ):
        raise ValueError("counter_missing")
    for value in _strings(data):
        if (
            UNSAFE.search(value)
            or _COMMAND.search(value)
            or normalize(sanitize(value)) != normalize(value)
        ):
            raise ValueError("unsafe")
    # Keep the number, sign, denominator, units and direction in their
    # original passage. Free hypotheses and questions cannot add numbers.
    narrative = {k: v for k, v in data.items() if k != "claims"}
    if any(
        MEASUREMENT.search(value) or _UNMEASURED_DURATION.search(value)
        for value in _strings(narrative)
    ):
        raise ValueError("unguarded_number")
    _check_inference(output)
    _check_controls(output, sources)
    _check_waiting_time(output, sources)
    evidence = " ".join(src.text for src in sources)
    from .history_reasoning import gap, page_design
    if reason := gap(sources):
        raise UnsupportedInference(reason)
    if version_partition(evidence) or page_design(evidence):
        _check_partition(output, sources)
    if separate_usage(evidence) and any(
        _MIXED_UNITS.search(value) for value in _strings(narrative)
    ):
        raise UnsupportedInference("incomparable")
    if any(s.role == "failure" for s in sources) and re.search(
        r"阴性(?:结果|证据)|验证失败|证实无效|negative (?:result|evidence)",
        str(narrative),
        re.IGNORECASE,
    ):
        raise UnsupportedInference("failure_as_negative")
    context = set().union(*(terms(src.text) for src in sources))
    # A familiar word in the question cannot vouch for an unrelated proposed check.
    if not all(
        terms(part) & context for part in (output.question, output.minimum_check)
    ):
        raise UnsupportedInference("unrelated")
    # Both alternatives must predict something about the records or their
    # proposed comparison. Repeating the topic in the title is insufficient.
    comparison = context | terms(output.minimum_check)
    if any(not terms(alt.prediction) & comparison for alt in output.alternatives):
        raise UnsupportedInference("indistinguishable")
    if not output.question.endswith(("?", "？")):
        raise ValueError("claim_as_fact")
    return data, "candidate"


def essential_refs(sources):
    return {f"R{i}" for i, src in enumerate(sources, 1) if src.critical}


def with_counters(card, sources):
    required = essential_refs(sources)
    card["counter_refs"] = sorted(required.union(card["counter_refs"]))
    if required:
        card["unknowns"].append("需先核对反例和未完成的记录，排除缺失或运行故障。")
    return card


def assess(candidate, sources, *, complete=True):
    tests = candidate["minimum_check"]
    resolved = any(src.role == "known" for src in sources)
    impact = 2 if any(stakes(s.text) for s in sources) else 1
    evidence = (
        2
        if len(
            {s.essence for s in sources if s.role in ("observation", "measurement", "report", "constraint")}
        )
        >= 2
        else 1
    )
    feasible = (
        2
        if re.search(
            r"已有|记录|表|原文|日志|分组|复算|核对|对齐|对照|现有|历史|existing|saved|compare|log",
            tests,
            re.IGNORECASE,
        )
        else 1
    )
    checked = essential_refs(sources).issubset(candidate["counter_refs"])
    alternatives = candidate["alternatives"]
    distinct = (
        all(
            len({normalize(item[key]) for item in alternatives}) == 2 for key in ("prediction", "explanation")
        )
        and len(normalize(candidate["stop_when"])) >= 4
    )
    return priority(
        impact,
        evidence,
        0 if resolved else 2 if complete else 1,
        2 if distinct else 1,
        feasible,
        counter=checked,
        verified=len({s.root or s.essence for s in sources if not s.derived}) >= 2,
    )


def rule_card(item, sources):
    if item["kind"] == "recount":
        first = ("样本筛选不同", "对齐样本编号后计数差异消失")
        second = ("计数口径不同", "同一批样本上仍然存在差异")
    elif item["kind"] == "analogy":
        first = ("原文中的条件也适用", "相同条件下仍有相反方向的结果")
        second = ("两边适用条件不同", "对齐对象和对照后矛盾消失")
    else:
        first = ("测量或记录口径不同", "按相同口径复算后方向一致")
        second = ("在相同口径下仍有分歧", "对齐后仍能找到相反方向的独立记录")
    caveats = ["方向差异尚不能证明原因，仍须核对条件和对照。"]
    if len(sources) == 2:
        first_raw, second_raw = sources
        _, converted = comparison_records(first_raw, second_raw)
        if converted is not second_raw.record:
            caveats.append(f"按时间单位换算，第二份原值 {second_raw.record['value']} "
                           f"{second_raw.record['unit']} 等于 {converted['value']:.12g} {converted['unit']}。")
    return {
        "outcome": "candidate",
        "question": item["title"],
        "decision_at_stake": item["impact"],
        "claims": [
            {"text": excerpt(src.text, 175), "ref_ids": [f"R{i}"]} for i, src in enumerate(sources, 1)
        ],
        "alternatives": [{"explanation": e, "prediction": p} for e, p in (first, second)],
        "counter_refs": ["R2"],
        "minimum_check": item["check"],
        "stop_when": item["stop"],
        "unknowns": caveats,
    }


# A rate needs an explicit accuracy label next to the entire count. A word
# elsewhere in the report could describe a different measure or a failure.
_ACCURACY = r"(?:正确|答对|准确|(?<![a-z])(?:accuracy|correct)\b)"
_COUNT_END = (
    r"(?=\s*(?:$|[，、。;；:：)）\]】!?！？（(]|[,.](?!\d)|"
    r"份|例|条|张|件|个|道|次|组|样本|来源|分组|设备|正确|答对|准确|"
    r"(?:correct|samples?|items?|group|source|and)\b))"
)


def _accuracy_total(text):
    total = re.search(r"(?<!\d)([0-9]{1,10})\s*/\s*([0-9]{1,10})" + _COUNT_END, text, re.IGNORECASE)
    if not total:
        return
    before = text[: total.start()].rstrip()
    label = re.search(
        _ACCURACY + r"(?:率|数|量|为|是|共|计|样本|题目|结果|[:=：]|\s)*$", before, re.IGNORECASE
    )
    if label:
        if not _NEGATION.search(before[: label.start()].rstrip()):
            return total
    elif (
        re.match(r"\s*" + _ACCURACY, text[total.end() :], re.IGNORECASE)
        and not re.search(r"[+\-−±/.,\d]$", before)
        and not _NEGATION.search(before)
    ):
        return total


def _counts(src):
    if src.role not in ("report", "observation", "measurement"):
        return
    return reported_counts(src.text)


def reported_units(text):
    """Only units explicitly declared in the report. Do not convert scales."""
    normalized = text.replace("：", ":").replace("，", ",").replace("；", ";")
    return set(re.findall(_FIELDS["unit"], normalized, re.IGNORECASE))


def reported_counts(text):
    """Parse a reported total with a complete group breakdown."""
    if re.search(r"预测值|模拟|预期|预计|故障|未完成|simulation|expected|hypothetical", text, re.IGNORECASE):
        return
    total = _accuracy_total(text)
    if not total:
        return
    k, n = map(int, total.groups())
    if not 0 <= k <= n or not 0 < n <= 10**9:
        return
    groups = re.findall(
        r"(?:来源|组|组别|样本|group|source|设备)\s*([甲乙丙丁A-Za-z])(?:组)?\s*[:=为]?\s*"
        r"([0-9]{1,10})(?:\s*/\s*([0-9]{1,10}))?" + _COUNT_END,
        text[total.end() :],
        re.IGNORECASE,
    )
    if len(groups) < 2:
        names = re.search(
            r"(?:来源|分组|组别|样本)\s*([甲乙丙丁A-Za-z])\s*[,、和/]\s*([甲乙丙丁A-Za-z])"
            r"(?:各|分别|为|共|计|样本|数|:|\s)*([0-9]{1,10})\s*[,、和/]\s*([0-9]{1,10})" + _COUNT_END,
            text[total.end() :],
        )
        if not names:
            return
        a, b, x, y = names.groups()
        groups = [(a, x, ""), (b, y, "")]
    counts = {name: int(den or num) for name, num, den in groups}
    if len(counts) != len(groups) or sum(counts.values()) != n or not all(counts.values()):
        return
    detail = {name: int(num) for name, num, den in groups if den}
    if detail and (
        sum(detail.values()) != k
        or detail.keys() != counts.keys()
        or any(v > counts[name] for name, v in detail.items())
    ):
        return
    return k, n, counts, detail


def has_strata(src):
    counts = _counts(src)
    return bool(counts and counts[-1])


def _same_totals(a, b):
    if a.subject != b.subject or incompatible(a, b):
        return False
    left, right = _counts(a), _counts(b)
    return bool(left and right and left[:3] == right[:3])


def with_details(entries):
    """Keep the original comparison order when a later report adds group counts.

    Equal overall scores are insufficient. Subject, denominators, group labels
    and each group's sample size must also match. Never mix competing tables.
    """
    selected = []
    ambiguous = set()
    for src in entries:
        if not _counts(src):
            selected.append(src)
            continue
        slot = next((i for i, other in enumerate(selected) if _same_totals(src, other)), None)
        if slot is None:
            selected.append(src)
        elif has_strata(src):
            if has_strata(selected[slot]) and _counts(selected[slot])[-1] != _counts(src)[-1]:
                ambiguous.add(slot)
            else:
                selected[slot] = src
    return [src for i, src in enumerate(selected) if i not in ambiguous]


def refines_totals(previous, current):
    return (
        all(_same_totals(a, b) for a, b in zip(previous[:2], current[:2]))
        and all(not has_strata(a) or _counts(a) == _counts(b) for a, b in zip(previous[:2], current[:2]))
        and any(not has_strata(a) and has_strata(b) for a, b in zip(previous[:2], current[:2]))
    )


def reweighted(old, new, new_hits, k):
    """Return exact rates. A rounded display value does not set a tolerance."""
    n=sum(old.values())
    adjusted=sum(Fraction(old[i]*new_hits[i], new[i]) for i in old)/n
    return adjusted,adjusted-Fraction(k,n)


def grouped(sources):
    """Use only reported numerators and denominators. Withhold attribution until strata are available."""
    if incompatible(*sources[:2]) or not worthwhile(sources):
        return
    first, second = (_counts(src) for src in sources[:2])
    if not first or not second:
        return
    k, n, old, old_hits = first
    m, p, new, new_hits = second
    if old.keys() != new.keys() or k * p == m * n or all(old[i] * p == new[i] * n for i in old):
        return
    label = next(iter(old))
    change = "下降" if m * n < k * p else "上升"
    detail = ""
    if new_hits:
        rate,gap = reweighted(old,new,new_hits,k)
        adjusted = float(rate)
        matches = not old_hits or all(old_hits[i] * new[i] == new_hits[i] * old[i] for i in old)
        if not gap and matches:
            detail = f"按上次构成复算为 {adjusted:.1%}，接近原总体。先核对采样人群和报告口径，暂缓重训。"
        elif not gap:
            detail = f"按上次构成复算为 {adjusted:.1%}，总体接近，但组内变化互相抵消，仍应分组检查。"
        else:
            detail = f"按上次构成复算为 {adjusted:.1%}，差异仍在。先核对组内表现和评测流程，再决定是否重训。"
        if old_hits:
            rates = "，".join(f"{i}组从{old_hits[i] / old[i]:.1%}到{new_hits[i] / new[i]:.1%}" for i in old)
            affected = [i for i in old if old_hits[i] * new[i] > new_hits[i] * old[i]]
            if affected:
                detail += f"先核对{'、'.join(affected)}组标注、模型版本和组内样本差异。"
            detail = rates + "。" + detail
        if not old_hits:
            detail += "旧组内正确数仍待核对，无法判定每组是否稳定。"
    elif old_hits:
        detail = "已有旧分组结果，用本次预测记录复算各组正确率，按旧占比加权并核对组内差异。"
    claims = [
        {
            "text": f"总体正确率为 {hit}/{size}（{hit / size:.1%}），{label}组占 {counts[label] / size:.1%}。",
            "ref_ids": [f"R{idx}"],
        }
        for idx, (hit, size, counts, _) in enumerate((first, second), 1)
    ]
    return {
        "outcome": "candidate",
        "question": f"准确率{change}与两次评测的样本构成有关吗？",
        "decision_at_stake": "这会影响是否值得先投入时间重训。"
        if any(stakes(s.text) for s in sources)
        else "这会影响先核对采样口径还是先复查评测流程。",
        "claims": claims,
        "alternatives": [
            {"explanation": "样本构成改变", "prediction": "在同一来源内表现接近，按原占比加权后总体差异缩小"},
            {"explanation": "组内表现改变", "prediction": "保持来源比例后仍有差异，至少一组表现改变"},
        ],
        "counter_refs": ["R2"],
        "minimum_check": detail or "用已有预测记录按来源分组复算正确率，再按原来的样本占比加权。",
        "stop_when": "若对齐样本构成后差异消失，先停止归因于模型。若仍有差异，检查组内表现与版本。",
        "unknowns": ["样本构成和组内表现可能同时变化，尚不能认定原因。"]
        if new_hits
        else ["尚缺分组正确数，不能从总分推断组内表现。"],
    }
