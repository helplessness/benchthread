"""Recognize a narrow, read-only question about the current composer's images.

This is only an optimization hint, never permission to read a file. Unknown
requests, partial selections and mixed tasks stay on the ordinary agent path.
"""

from __future__ import annotations

import re
from typing import Any

from ..context.tool_router import ToolDefinitionRouter
from ..message_context import is_real_user_message


_VISUAL = re.compile(
    r"看图|[张幅]图|图[片像表标中里上一二12]|上传的图|画面|画了|画的|照片|相片|截图|草图|"
    r"什么颜色|什么形状|什么色|是什么[字图]|(?:读出|顶部|底部|中间|左边|右边).{0,8}(?:编号|数字|文字)|"
    r"\b(?:pictures?|images?|photos?|screenshots?|sketch(?:es)?|ocr|what colou?r|what shape)\b", re.I,
)
_IMPLICIT = re.compile(
    r"(?:请|麻烦)?(?:帮我|给我)?(?:(?:描述|识别|看看|看一下)(?:一下|下)?|这是什么|这是什么东西)|"
    r"(?:please )?(?:describe (?:this|it)|what is this)", re.I,
)
_REQUEST = re.compile(
    r"描述|识别|读出|提取|看[看图一下]|说[出说一]|观察|什么|啥|哪些|多少|几[个只根张种]|"
    r"有[没无]|第几|哪[个种张根里]|吗|[?？]|"
    r"\b(?:describe|read|extract|identify|list|tell|what|which|how many|ocr)\b", re.I,
)
_BOTH = re.compile(
    r"(?:两|2|逐|每)[张幅](?:图|附|照|草|截)|两个附件|这些图|各图|所有[图附]|全部[图附]|"
    r"\b(?:both|each|two|all) (?:of )?(?:the )?(?:images?|pictures?|photos?|attachments?|sketches)\b", re.I,
)
_FIRST = re.compile(r"图\s*[一1]|第[一1]张|\b(?:first|(?:image|picture) 1)\b", re.I)
_SECOND = re.compile(r"图\s*[二2]|第[二2]张|\b(?:second|(?:image|picture) 2)\b", re.I)
_OTHER_INTENT = re.compile(
    r"不|别|禁|勿|拒绝|仅|只(?:看|用|查|读|描述|识别|回答|需要)|忽略|跳过|排除|除了?|先问|确认|等我|"
    r"工具|模型|外[发传]|上传(?!的|了)|发送|联网|本地|私密|隐私|密码|密钥|令牌|敏感|保密|"
    r"修改|改[成为下动]|调整|实现|生成|重[做画绘]|绘制|复刻|还原|制作|设计|优化|修[复改]|编辑|美化|"
    r"分享|邮件|转发|发布|复制|粘贴|重命名|导入|启动|提醒|安排|下载|转成|转换|压缩|提交|发给|传到|"
    r"导出|保存|另存|写入|删除|创建|新建|打开|运行|调用|执行|代码|脚本|文件|项目|"
    r"流程|任务|搜索|查[询找]|检索|参考|结合|之前|上[次轮]|继续|根据|按照|建议|方案|"
    r"诊断|原因|为什么|如何|怎么|翻译|计算|分析|研究|验证|复[核查]|核[对实]|"
    r"[\x00-\x09#@/$\\<>={}\[\]]|\.{2}|[0-9]{4,}|"
    r"\b(?:no|not|never|without|don['’]?t|only|except|skip|ignore|email|share|publish|"
    r"wait|ask|confirm|private|secret|sensitive|password|key|token|tool|model|upload|send|online|"
    r"local|file|code|edit|change|fix|create|make|draw|implement|generate|save|write|search|"
    r"run|execute|then|workflow|compare|verify|why|translate|analy[sz]e|previous|earlier)\b", re.I,
)
_PRIOR_LIMIT = re.compile(
    r"(?:不要|禁止|不许|不得|不准|别|不允许|不能|不用|未经|先问|需确认|仅限|只用|勿).{0,36}"
    r"(?:调用|工具|识图|图片|读取|外传|发送|上传|分享|联网|模型|第三方)|"
    r"(?:图片|识图|附件|工具|模型).{0,32}(?:不许|不得|禁止|不要|不能|先问|许可|同意|确认)|"
    r"\b(?:never|without|do not|don['’]?t|ask me|permission|only use)\b.{0,48}"
    r"\b(?:tools?|images?|attachments?|photos?|share|send|external|models?|upload)\b", re.I,
)


def composer_image_question(message: str, refs: Any, images: list[dict[str, Any]], *, history=()) -> str:
    """Strip only exact composer blocks, bound in order to structured uploads."""
    if not (1 <= len(images) <= 2 and isinstance(refs, list) and len(refs) == len(images)):
        return ""
    question, *blocks = message.strip().split("\n\n### File: ")
    question = question.strip()
    if not (0 < len(question) <= 280 and len(blocks) == len(images)):
        return ""
    for ref, image, block in zip(refs, images, blocks):
        if not isinstance(ref, dict) or image.get("source") != "user_upload":
            return ""
        name = str(ref.get("name") or "")
        path = str(ref.get("path") or "")
        relative = str(image.get("relative_path") or "")
        if (not relative.startswith("upload/") or not name or "\n" in name or "\n" in path
                or path.removeprefix("/workspace/") != relative):
            return ""
        alt = re.sub(r"([\\\[\]])", r"\\\1", name)
        target = f"<{path}>" if re.search(r"\s", path) else path
        if block != f"{name}\n\n![{alt}]({target})":
            return ""
    # A request to report uncertainty isn't an opt-out. Keep it in the
    # question sent to the reader; never strip other negative qualifiers.
    check = re.sub(r"不要猜(?:测)?|不确定|看不清|不清楚|分别|识别|不太清晰", "", question)
    if ToolDefinitionRouter.forbids_tools(question.lower()) or _OTHER_INTENT.search(check):
        return ""
    if set(ToolDefinitionRouter().categories_for(messages=[], goal=question)) - {"text", "visual", "memory"}:
        return ""
    if not _IMPLICIT.fullmatch(question.rstrip("。？?！!.")) and not (
        _VISUAL.search(question) and _REQUEST.search(question)
    ):
        return ""
    if len(images) == 2:
        first, second = bool(_FIRST.search(question)), bool(_SECOND.search(question))
        if first != second or not (first or _BOTH.search(question)):
            return ""
    # The ordinary model sees prior user constraints before proposing a read.
    # Keep that ordering whenever this conversation contains a possible opt-out.
    for prior in reversed(history or ()):
        if is_real_user_message(prior) and _PRIOR_LIMIT.search(prior.content):
            return ""
    return question
