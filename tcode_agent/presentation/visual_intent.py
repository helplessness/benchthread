"""Turn-local hints shared by tool selection and the style response.

The hint only selects a possible presentation. All data, the final choice
of representation and the actual tool call still come from the agent.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

from ..message_context import is_real_user_message


_TEXT_ONLY = re.compile(
    r"(?:只|仅|光)(?:需要?|要|用|给我?|输出|返回|说)?(?:纯?文字|文本|一句话|结论|答案|数字|表格|代码)"
    r"|(?:用|请|就|限)一句话|一句话(?:回答|解释|概括|就行)"
    r"|(?:先不|不用|无需|不要|暂不)分析|(?:只|仅)?回(?:复|一句|个)?[“「 ]?收到"
    r"|(?:不要|不用|无需|别|禁止|不需要|不必|不想要)(?:再|生成|做|用|任何|展示|创建|给我|输出|显示|调用|使用){0,3}"
    r"(?:画|绘|图|可视化|交互|页面|智能\s*ui|调用工具|使用工具|工具)"
    r"|\b(?:text only|plain text|just the (?:answer|number)|in one sentence|"
    r"no (?:charts?|graphs?|visuals?|tools?)|without (?:tools|a (?:chart|graph)))\b", re.I,
)
_OTHER_TASK = re.compile(
    r"(?:开发|编写|修改|修复|实现|重构|调试|写个|写一)[^。？！\n]{0,24}(?:功能|组件|程序|接口|脚本|代码|应用|网站|网页|测试)"
    r"|(?:导出|保存为|下载|生成)[^。？！\n]{0,16}(?:文件|excel|ppt|pdf|html|csv)"
    r"|(?:翻译|润色|改写|转写|浏览器|源代码|代码块|文件路径|目录路径|合并分支|分支合并|切换分支|远程分支|分支冲突|项目代码)"
    r"|(?<![a-z])(?:git|github|mermaid|javascript|typescript|python|sql|react|solidjs|browser|translate|rewrite|source code)(?![a-z])"
    r"|\b(?:implement|debug|refactor|fix|test|edit|review)\b.{0,50}\b(?:code|component|branch|file|script|app|api)\b", re.I,
)
_TREND = re.compile(
    r"走势|趋势|拐点|波动|反超|赶超|转折|增长最快|涨幅|环比|同比|随.{0,6}变"
    r"|\b(?:trends?|overtake|crossover|change over time|month.over.month|fluctuat\w*)\b", re.I,
)
_PERIODS = re.compile(
    r"[每逐各按][天日周月年季]|[上下]半年|过去\s*\d+\s*(?:个)?[天日周月年季]"
    r"|\d+\s*[年月日周季]?\s*(?:至|到|[-–~～])\s*\d+\s*[年月日周季]"
    r"|\b(?:daily|weekly|monthly|quarterly|yearly|over time)\b", re.I,
)
_COMPARE = re.compile(r"比较|对比|差距|变化|差别|区别|差异|分布|排名|排序|各占|\b(?:compare|differ\w*|breakdown|rank)\b", re.I)
_REFERENCE = re.compile(
    r"刚才|刚刚|上面|上述|前面|上条|上轮|上一轮|这[两几些组批]|它们|这份数据|那两"
    r"|\b(?:those|these|above|previous|earlier|that data|their trends?)\b", re.I,
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_EXPLORE = re.compile(
    r"(?:自己|自行|反复|随时|来回|手动|试着|自由).{0,9}(?:调|改|试|换|改变|设置)"
    r"|(?:调节|调整|改变|改动|换几个|换不同|拖动).{0,18}(?:看|影响|怎么变|会怎样|变化|会如何|盈亏|回本)"
    r"|(?:切换|筛选).{0,15}(?:查看|看看|对比|比较|分别|变化)"
    r"|(?:在|从).{0,14}\d.{0,6}(?:到|至|[~～–-]).{0,4}\d.{0,32}(?:回本|保本|不亏|盈亏|收支平衡|利润)"
    r"|\b(?:experiment with|play with|vary|adjust|try different|what if I change)\b", re.I,
)
_CUSTOM_CALCULATION = re.compile(
    r"切换|筛选|下拉|联动|根号|开方|平方根|对数|指数增长|复利|幂次|三角函数|正弦|余弦|单摆|摆长"
    r"|\b(?:switch|filter|select|dropdown|square root|compound interest|exponential|logarithm|pendulum)\b", re.I,
)


def prefers_text(goal: str) -> bool:
    return bool(_TEXT_ONLY.search(goal))


def _prior_values(goal: str, messages: Sequence) -> int:
    """Use a count, never previous instructions, to disambiguate a follow-up."""
    if not messages or not _REFERENCE.search(goal):
        return 0
    turns = (m for m in reversed(messages) if is_real_user_message(m, include_image_only=True))
    current = next(turns, None)
    if current is None or str(getattr(current, "content", "") or "").strip().casefold() != goal.strip().casefold():
        return 0
    previous = next(turns, None)
    metadata = getattr(previous, "metadata", None)
    if not previous or (isinstance(metadata, dict) and metadata.get("side_chat_context")):
        return 0
    return len(_NUMBER.findall(str(getattr(previous, "content", "") or "")[:4000]))


def suggested_visual(goal: str, messages: Sequence = ()) -> str:
    """Recognize a benefit to exploration, not a mere mention of a chart."""
    text = goal.strip()[:4000]
    if not text or prefers_text(text) or _OTHER_TASK.search(text):
        return ""
    values = len(_NUMBER.findall(text))
    previous = _prior_values(goal, messages) if values < 3 else 0
    values = max(values, previous)
    if values >= 2 and _EXPLORE.search(text):
        # Numeric sliders cannot represent a category selection or an arbitrary formula.
        if _CUSTOM_CALCULATION.search(text):
            return "custom_model"
        return "model"
    if values >= 6 and re.search(r"相关性?|关联|成对|正比|负相关|correlat|association", text, re.I):
        return "scatter"
    if values >= 4 and (_TREND.search(text) or (_PERIODS.search(text) and _COMPARE.search(text))):
        return "line"
    if values >= 3 and _COMPARE.search(text) and (previous or re.search(
        r"分别|各自|各区|各类|各项|各组|依次|各部门|各渠道|[、，,;；].*[、，,;；]|respectively", text, re.I,
    )):
        return "bar"
    if (re.search(r"环节|流程|路径|步骤|流转|先后顺序|\b(?:process|workflow|steps?|paths?)\b", text, re.I)
            and re.search(r"如果|否则|失败|异常|分支|走向|回到|分别经过|要经过|要经历|what if|branch|fail", text, re.I)):
        return "flowchart"
    if (re.search(r"部件|组件|零件|组成部分|parts|components", text, re.I)
            and re.search(r"怎么配合|如何配合|怎么连接|如何连接|各自|分别|工作原理|work together|fit together", text, re.I)):
        return "structure"
    return ""
