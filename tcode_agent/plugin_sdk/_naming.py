"""Workspace package names are stricter than identifiers in legacy manifests."""
import re


def workspace_plugin_name(name: object) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        raise ValueError(
            "工作区插件名称须为 1–64 个字符，以小写英文字母或数字开头，其余可用小写英文字母、数字、"
            "连字符和下划线。含点号等旧标识的清单仍可读取，请由作者选用新名称后重新打包。"
        )
    return name
