"""Conservative agreement between a delivered question and an independent review.

Only the host reads the original requirements. No learned text or past verdict
enters either verifier. Do not use the fuzzy retrieval/merge score for credit.
"""

from __future__ import annotations

import re
from collections import Counter

from .experience import _directions, _method, _words, safe_lesson

# Ignore routine wording for subject lookup only. It can be a meaningful
# business term, so never strip it when comparing or deduplicating checks.
_FRAME = re.compile(r"是否(?:已经|已)?|有没有|能否|按当次要求|核(?:对|查|实)|复核|检查|确认|[，？]")
_ROUTINE = re.compile(
    r"文件|写入|回读|读回|路径|读取|输出|新建|存在|内容|一致|完整|目标|"
    r"结果|规则|要求|正确|数据|表头|列名|格式|排序|顺序|全部|按需|记录|符合|与|和|的|了|并|"
    r"直接|原件|原有|原始|操作|成功|创建|之前|之后|已经|写前|写后|相同|相符|指定|再读|读写"
)


def _core(question):
    return _ROUTINE.sub(" ", _FRAME.sub(" ", question))


def substantive(question):
    """A repeatable file-handling receipt alone says nothing about the calculation."""
    return len(_words(_core(question))) >= 3


def lost_subject(lesson, request, projected):
    """Did the privacy filter remove all local subject evidence for any check?"""
    original = _words(_core(request))
    visible = _words(_core(projected))
    for question in lesson["checks"]:
        grounded = _words(_core(question)) & original
        if len(grounded) >= 3 and grounded.isdisjoint(visible):
            return True
    return False


def _clauses(objective, words):
    for part in re.split(r"[。；！？\n]", objective):
        clause = part.strip()
        overlap = len(words & _words(clause))
        if overlap >= 3:
            yield overlap, clause


def _anchor(question, objective):
    """Find one complete, uniquely supported user clause. Preserve its boundaries and values."""
    words = _words(_core(question))
    if len(words) < 3:
        return ""
    candidates = [(n, s) for n, s in _clauses(objective, words) if 8 <= len(s) <= 160]
    candidates.sort(reverse=True)
    if not candidates:
        return ""
    if "减" in question:
        # A field glossary can outscore the actual calculation. It must
        # never be used to justify a different (or reversed) subtraction.
        formulas = [m for _, s in candidates if (m := _SUBTRACTION.fullmatch(s))]
        if formulas:
            bound = [m[0] for m in formulas if (op := _operation(m, objective)) and op.search(_method(question))]
            return bound[0] if len(bound) == 1 else ""
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        return ""
    return candidates[0][1]


def applicable(lesson, origin, current):
    """Do not carry a task-specific question on shared read/write boilerplate alone.

    Retrieval may generalise terminology. If the check has a specific anchor
    in the source, there must be support for its subject in the new request.
    A successful match here never awards a vote.
    """
    for question in lesson["checks"]:
        if not substantive(question):
            return False
        rule = _anchor(question, origin)
        if rule and len(_words(_core(question)) & _words(rule) & _words(current)) < 3:
            return False
    return True


_EVENT = re.compile(
    r"(每[\u4e00-\u9fff]{1,2}?一[个项条行份笔件张箱批次台本包卷组枚单块片段支套])"
    r"[\u4e00-\u9fff]{0,4}，(先[^，、先再]{2,24})，(再[^，、先再]{2,24})$"
)
_SUBTRACTION = re.compile(
    r"^用([\u4e00-\u9fff]{2,12}?)减去?([\u4e00-\u9fff]{2,12})，"
    r"(?:计算|核算|求出)每([项条笔行件单个批组][\u4e00-\u9fff]{0,5}?)的([\u4e00-\u9fff]{3,12}数)$"
)


def _operation(formula, task):
    """Bind named operands to one explicit definition, without evaluating user text.

    A minus the sum of B and C is grouped. A minus B plus C is not.
    Only the grouped form can stand for a term defined by that exact sum.
    """
    operands = []
    clauses = [part.strip() for part in re.split(r"[。；！？\n]", task)]
    for term in (formula[1], formula[2]):
        definitions = [c.removeprefix(term + "等于") for c in clauses if c.startswith(term + "等于")]
        if not definitions:
            operands.append(term)
            continue
        if len(definitions) != 1 or definitions[0].count("加") != 1:
            return None
        a, b = definitions[0].split("加")
        if (term in (a, b) or not all(re.fullmatch(r"[\u4e00-\u9fff]{2,12}", name) for name in (a, b))
                or re.search(r"减|乘|除|等于|与|和|或|再|不|未|仅|只|且|若|则|如果", a + b)):
            return None
        operands.append(f"(?:{term}|{a}和{b}之和)")
    # Match the entire expression, not a suffix of an aggregate or the
    # prefix of another operation on the right operand.
    return re.compile(r"(?:(?<=按)|(?<=用)|(?<=以)|(?<=核对)|(?<=复核)|(?<=计算)|(?<=检查)|^)"
                      + "减去?".join(operands)
                      + r"(?=的(?:顺序|次序|差值|差额|结果)|核对|核查|复核|检查|计算|核算|[，、]|$)")


def _event_form(text, event):
    """Resolve 每次 only when the two ordered actions are explicitly grounded."""
    unit, first, second = event.groups()
    trigger = event[0].partition("，")[0].replace("一", "", 1)
    if _LIMITS.search(trigger) or re.search(r"或|以及|和|分别|每.+每", trigger):
        return None
    head = re.match(r"是否按(?:每次|" + unit + ")", text)
    if not head or text.count("先") != 1 or text.count("再") != 1:
        return None
    tail = text[head.end():].replace("、且", "且", 1)
    # An omitted repeated object must be the same noun as in the first
    # action. Never remove a quantity from the action being compared.
    if tail.startswith(first + second):
        return tail
    for size in range(2, 5):
        obj = second[-size:]
        if (first.endswith(obj) and re.fullmatch(r"[\u4e00-\u9fff]+", obj)
                and not _LIMITS.search(obj) and len(second) - size >= 4
                and tail.startswith(first + second[:-size] + "且")):
            return tail
    return None


def _result_names(result, signed):
    yield result
    if signed:
        for i in range(2, len(result) - 1):
            for sign in ("的符号和", "正负和"):
                yield result[:i] + sign + result[i:]


def _difference_form(text, formula):
    """Retain both operands, the subject and the complete unit of the requested result."""
    x, y, unit, result = formula.groups()
    match = re.match("是否按" + x + "减去?" + y + r"(?:的(?:顺序|次序))?核对", text)
    if not match:
        return None
    tail = text[match.end():]
    for form in _result_names(result, signed=True):
        if tail.endswith(form):
            return tail.removesuffix(form).removesuffix("各" + unit + "的")
    return None


def _signed_clause(task, rule):
    following = task.partition(rule + "。")[2].split("。", 1)[0]
    if (following.count("负整数") == following.count("正整数") == 1
            and "零" in following and not re.search(r"绝对值|不得|禁止|不填|无需|不用|不要", following)):
        return following
    return ""


def _same_method(a, b, rule, origin="", current=""):
    """Allow one grammatical contraction only if the complete user clause licenses it.

    Do not strip 的, 一, 那 or 同 globally. They can change cardinality or
    membership. These alternatives are for corroboration, never for merging
    records without access to both source requirements.
    """
    left, right = _method(a), _method(b)
    if left == right:
        return True
    event = _EVENT.fullmatch(rule)
    if event:
        x = _event_form(left, event)
        if x and x == _event_form(right, event):
            return True
    formula = _SUBTRACTION.fullmatch(rule)
    if formula:
        op = _operation(formula, origin)
        if not op or op != _operation(formula, current):
            return False
        named = formula[1] + "减" + formula[2]
        left, right = op.sub(named, left), op.sub(named, right)
        if left == right:
            return True
        signed = _signed_clause(origin, rule)
        if not signed or signed != _signed_clause(current, rule):
            return False
        x = _difference_form(left, formula)
        if x is not None and x == _difference_form(right, formula):
            return True
    # In a comparative selection, the final singular classifier may be
    # definite or indefinite. The adjective, unit and context have to stay.
    for m in re.finditer(
        r"([最更][大小高低早晚长短多少快慢]的)(?:那一?|一)([个项条行份笔件张])(?=$|[，、])", rule
    ):
        modifier, unit = m.groups()
        for form in ("那", "那一", "一"):
            ending = modifier + form + unit
            if left.endswith(ending):
                prefix = left.removesuffix(ending)
                return any(right == prefix + modifier + other + unit for other in ("那", "那一", "一"))
    # A noun grouping stated in full may be shortened. Keep the grouped
    # noun and the beginning of its object verbatim on both sides.
    for m in re.finditer(r"同一([\u4e00-\u9fff]{2,6}?)的([\u4e00-\u9fff]{2})", rule):
        subject, obj = m.groups()
        phrase = re.compile(r"(?<=[按对])同一?" + subject + "的?" + obj)
        if len(phrase.findall(left)) == len(phrase.findall(right)) == 1:
            return phrase.sub(m[0], left) == phrase.sub(m[0], right)
    return False


_RECIPIENT = re.compile(
    r"([\u4e00-\u9fff]{0,16}?(?:给|为|帮))([\u4e00-\u9fff]{2,16}?)"
    r"((?:核对|复核|检查|核实)[\u4e00-\u9fff]{5,40})。"
)
_IO_NAME = re.compile(
    r"((?:读取|读入|写入|写到|保存为|保存到)(?:并(?:核对|复核|检查|核实))?[ \t]*)"
    r"([a-zA-Z][a-zA-Z0-9_-]{0,95})(?=\.[a-zA-Z][a-zA-Z0-9]{0,9}\b)", re.ASCII
)


def _request_shape(request, checks, rule):
    """Only the recipient of an introductory request and simple I/O names may vary.

    Require the whole remaining specification, including unrelated clauses,
    to be identical. Never mask a rule, selector or named operand of a check.
    """
    intro = _RECIPIENT.match(request)
    if not intro:
        return None
    lead, name, action = intro.groups()
    body = request[intro.end():]
    if (rule not in body or len(_words(_core(action)) & _words(_core(checks))) < 3
            or _LIMITS.search(name) or _directions(name)
            or re.search(r"按|已|须|需|限|包含|含有|排除|选择|每|全部|所有|核对|复核|检查|核实", name)
            or _words(name) & _words(checks + " " + action + " " + body)):
        return None
    # Preserve repeated references and file types. A changed operand, file
    # count, alias or instruction anywhere else must still break the match.
    names = {}

    parts = _IO_NAME.split(body)
    for i in range(2, len(parts), 3):
        parts[i] = names.setdefault(parts[i], len(names))
    return lead, action, parts


_COUNTED = re.compile(r"([零〇一二三四五六七八九十百千万两]+)([个件张条笔份台枚次块包箱段组行项][\u4e00-\u9fff]{2})")


def _counts(text):
    # Veto only on a named object. A number elsewhere in the same sentence
    # is not interchangeable, even if it has the same classifier.
    result = {}
    for number, name in _COUNTED.findall(text):
        result.setdefault(name, set()).add(number.replace("两", "二").replace("〇", "零"))
    return result


def _consistent_operation(rule, old, new, origin, current):
    """Veto contradicting the user even when two reviewers make the same mistake."""
    quantities = _counts(old + " " + new)
    if quantities:
        source, target = _counts(origin), _counts(current)
        for name, amounts in quantities.items():
            if source.get(name) != target.get(name) or name in source and not amounts <= source[name]:
                return False
    checks = (_method(old), _method(new))
    for token in ("减", "除以"):
        if rule.count(token) != 1:
            continue
        before, after = map(_words, rule.split(token))
        for check in checks:
            if check.count(token) == 1:
                a, b = map(_words, check.split(token))
                if a & (after - before) and b & (before - after) and not a & (before - after):
                    return False
    formula = _SUBTRACTION.fullmatch(rule)
    if formula:
        x, y, _, result = formula.groups()
        operation = _operation(formula, origin)
        signed = _signed_clause(origin, rule)
        if not operation or operation != _operation(formula, current) or signed != _signed_clause(current, rule):
            return False
        results = tuple(_result_names(result, signed))
        for check in checks:
            if signed and "绝对值" in check:
                return False
            if re.search(x + r"(?:加上?|乘以?|除以)" + y, check):
                return False
            if "减" in check:
                if check.count("减") != 1 or not operation.search(check):
                    return False
                if check.endswith("数") and not check.endswith(results):
                    return False
    event = _EVENT.fullmatch(rule)
    if event and any(re.search(r"每[^，、先再]{1,8}先", q) for q in checks):
        if any(not _event_form(q, event) for q in checks):
            return False
        if any(sum(bool(_EVENT.fullmatch(c.strip())) for c in re.split(r"[。；！？\n]", task)) != 1
               for task in (origin, current)):
            return False
    return True


def _shared_rule(old, new, origin, current):
    left, right = _core(old), _core(new)
    if not substantive(old) or not substantive(new):
        return ""
    rule = _anchor(old, origin)
    if not rule or rule != _anchor(new, current) or not _consistent_operation(rule, old, new, origin, current):
        return ""
    # A secondary condition can change while the strongest anchor stays
    # the same. Use the union so either question can expose that change.
    words = _words(left) | _words(right)
    if list(_clauses(origin, words)) != list(_clauses(current, words)):
        checks = old + " " + new
        shape = _request_shape(origin, checks, rule)
        if not shape or shape != _request_shape(current, checks, rule):
            return ""
    return rule


def _match(old, new, origin, current):
    rule = _shared_rule(old, new, origin, current)
    if not rule:
        return ""
    if old == new:
        return "exact"
    if _directions(old) != _directions(new) or not _same_method(old, new, rule, origin, current):
        return ""
    return "rule" if len(_words(_core(old)) & _words(_core(new)) & _words(rule)) >= 3 else ""


def agreement(lesson, proposal, origin, current):
    """A partial match cannot promote a whole bundle. Question order may change."""
    if (not origin or not current or not safe_lesson(lesson) or not safe_lesson(proposal)
            or lesson["scope"] != proposal["scope"]):
        return ""
    if len(lesson["checks"]) != len(proposal["checks"]):
        return ""
    checks = proposal["checks"]
    for order in (checks, reversed(checks)):
        reasons = [_match(a, b, origin, current) for a, b in zip(lesson["checks"], order)]
        if all(reasons):
            return "rule" if "rule" in reasons else "exact"
    return ""


# These are vetoes, never sufficient evidence for a positive judgment. Keep
# numbers, polarity, quantifiers, comparisons and sequencing even if a judge
# would consider them implicit. Do not normalise business nouns with _core.
_LIMITS = re.compile(
    r"[零〇一二三四五六七八九十百千万两]+|不|未|无|非|禁止|严禁|仅|只|除外|任意|至少|至多|恰好|"
    r"大于|小于|等于|超过|不足|早于|晚于|上限|下限|[最更][大小高低早晚长短多少快慢]|"
    r"[升降逆倒正]序|反向|相反|颠倒|反转|[向往][上下]|[逐每按][年月周日天时]|先(?!后)|再|之前|之后|"
    r"合计|汇总|合并|拆分|求和|平均|总额|差额|金额|数量|人数|人次|次数|比率|单位|取整|去重|绝对值|"
    r"确认|登记|启用|生效|有效|失效|通过|核查结果|复核的"
)
_NONCOMMUTATIVE = re.compile(
    r"(?:和|与|及|相|之)[^，、且]*差|差额|差值|减|除|比|率|先|再|顺序|次序|以前|以后|之前|之后|依次|优先"
)
_REVIEW_STEP = re.compile(r"(逐[项条个批])(?:核对|复核|检查|核查|核实)(?!的|结果|时间|日期|人员)")
_EXCEPT = re.compile(r"除(?:了)?([\u4e00-\u9fff]{2,8}?)(?:以)?外")


def _comparison_form(text):
    """For admission only. Never merge or award credit on this projection."""
    text = _REVIEW_STEP.sub(r"\1核对", text)
    text = re.sub(r"之间(?=的差(?:额|值))", "", text)
    return text.replace("所有", "全部").replace("是否存在", "有没有")


def _ordered_terms(a, b, shared):
    """Protect operand order without imposing an order on independent conditions."""
    # A review verb may move past the grouping noun. Ignore its adverb
    # only when it modifies the review on both sides, never an operand.
    framing = set(_REVIEW_STEP.findall(a)) & set(_REVIEW_STEP.findall(b))
    terms = [word for word in shared - framing if a.count(word) == b.count(word) == 1]
    return sorted(terms, key=a.index) == sorted(terms, key=b.index)


def _modifier_context(rule, left, right):
    """An exception to an aggregate can still be subject to a separate limit.

    Resolve the excluded group and the constrained field from the original
    rule. Keep both obligations in both questions. Only the judge gets to
    decide whether their wording really implies the same limit.
    """
    def limits(text, other):
        # A prohibition and a report of a non-action can express the same
        # check. Require the same object even to ask. Never recast the text
        # sent to the judge or conflate these with a positive requirement.
        modifiers = Counter(_LIMITS.findall(text))
        for match in re.finditer(r"(禁止|严禁)(?:把|将)?([\u4e00-\u9fff]{2})", text):
            if re.search(r"未(?:把|将)?" + match[2], other):
                modifiers[match[1]] -= 1
                modifiers["未"] += 1
        return modifiers

    ordinary = None
    if limits(left, right) == limits(right, left) and _EXCEPT.findall(left) == _EXCEPT.findall(right):
        ordinary = rule, left, right
    parts = re.split("[，、]", rule)
    groups = _EXCEPT.findall(parts[0])
    if len(parts) != 2 or len(groups) != 1:
        return ordinary
    group = groups[0]
    limit = re.fullmatch(group + r"(?:仍|也)?[要须需应]?满足([\u4e00-\u9fff]{2,8})限制", parts[1])
    if not limit or "确认" in rule:
        return ordinary
    check = re.compile(
        group + r"(?:[仍也]?[要须需应]?满足|[只仅]?(?:核对|检查|校验|复核))"
        + limit[1] + r"(?:限制)?(?=$|[来以]?(?:核对|核查|复核|检查))"
    )
    exception = re.compile(r"除(?:了)?" + group + r"(?:以)?外")
    forms = []
    for text in (rule, left, right):
        clauses = re.split("[，、]", exception.sub("非" + group, text))
        if len(clauses) != 2 or any(c.count(group) != 1 for c in clauses):
            return None
        primary, secondary = clauses
        if "非" + group not in primary:
            return None
        secondary = re.sub(r"^并确认(?=" + group + r"仍[要须需应]?满足)", "", secondary)
        if not check.match(secondary):
            return None
        forms.append((primary.replace("累加", "求和"), secondary))
    x, y = ("，".join(form) for form in forms[1:])
    if limits(x, y) != limits(y, x):
        return None
    heads = tuple(x for x, _ in forms)
    if len(set.intersection(*(_words(_core(x)) for x in heads)) - _words("非" + group)) < 3:
        return None
    return heads


def semantic_pair(lesson, proposal, origin, current):
    """Admit only a narrow paraphrase for a separate, post-verdict comparison.

    Missing modifiers from the original rule, even when neither direction
    nor numerical bounds changed, cannot be supplied by a language model.
    """
    if (not origin or not current or not safe_lesson(lesson) or not safe_lesson(proposal)
            or lesson["scope"] != proposal["scope"] or len(lesson["checks"]) != 1
            or len(proposal["checks"]) != 1):
        return None
    a, b = lesson["checks"][0], proposal["checks"][0]
    rule = _shared_rule(a, b, origin, current)
    if not rule or _directions(a) != _directions(b):
        return None
    left, right = _method(a), _method(b)
    if left == right:
        return None
    left, right = _comparison_form(left), _comparison_form(right)
    shared = _words(_core(a)) & _words(_core(b))
    if len(shared & _words(rule)) < 3 or len(shared) < 5:
        return None
    if _NONCOMMUTATIVE.search(left + right) and not _ordered_terms(left, right, shared):
        return None
    context = _modifier_context(rule, left, right)
    if not context:
        return None
    # A dropped two-character qualification (e.g. a field modifier) matters
    # even inside a long, otherwise identical sentence.
    anchor, x, y = context
    rule_words = _words(anchor.replace("所有", "全部"))
    for src, dst in ((x, y), (y, x)):
        if any(set(word).isdisjoint(dst) for word in _words(src) & rule_words):
            return None
    for src, dst in ((left, right), (right, left)):
        # An added object is often not even mentioned in the anchored clause.
        if any(noun not in dst for noun in re.findall(r"(?:和|以及|另算|另计|或)([\u4e00-\u9fff]{2})", src)):
            return None
    return a, b
