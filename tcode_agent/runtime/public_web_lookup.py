"""The URL handoff for an explicit, read-only public information lookup."""
import re
from urllib.parse import urlsplit

from .source_receipts import source_url


def needs_public_entry(text: str) -> bool:
    """Recognize explicit source-seeking; leave ambiguous and execution tasks alone."""
    if re.search(
        r"https?://|\bwww\.|(?:不要|不用|不必|别|禁止)[^，。！？\n]{0,12}(?:联网|上网|搜索|工具|浏览器)"
        r"|(?:只|仅)(?:用|看|根据|使用)(?:附件|本地|已提供)|不允许联网|\b(?:without tools|offline|do not (?:browse|search|use tools))\b"
        r"|论文|文献|\b(?:paper|literature)\b|下载|部署|执行|修改|提交|点击|登录|"
        r"(?:帮我|请)(?:直接)?(?:运行|安装|购买|发送|填写)|"
        r"\b(?:deploy|download|execute|modify|click|log in)\b",
        text, re.I,
    ):
        return False
    return bool(re.search(
        r"官网|官方网站|官方(?:文档|说明|资料|发布)|联网查|上网查|网上查|搜索公开|"
        r"(?:查找|检索|查一下|查询|核对)[^。！？\n]{0,64}(?:最新|公开|版本|网页)|"
        r"(?:^|[。！？\n])\s*(?:请|帮我)?\s*调研|"
        r"\b(?:official (?:website|documentation|docs|sources|release notes)|"
        r"search the web|look up the latest)\b",
        text, re.I,
    ))


def candidate_url(raw: object) -> str:
    """Use the existing public citation format; downstream tools still enforce network policy."""
    url = source_url(raw)
    return url if url and urlsplit(url).username is None else ""
