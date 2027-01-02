"""Entity identity from approved type definitions and installed data profiles."""
from __future__ import annotations

import re
from functools import lru_cache

from ..plugins.packaged import contributions

KIND = re.compile(r"[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{0,63}")
_NAMESPACE = re.compile(r"[a-z][a-z0-9_.-]{0,47}")
_VALUE = re.compile(r"[a-z0-9._-]{1,96}")


def validate_identity(rule):
    """Workspace settings are bounded values only. No scripts or regular expressions."""
    flags = {"parent_scoped", "reference_required"}
    lists = {"aliases": KIND, "namespaces": _NAMESPACE, "parent_names": None}
    if not isinstance(rule, dict) or rule.keys() - flags - lists.keys():
        raise ValueError("无效的实体身份字段")
    for key, value in rule.items():
        if key in flags:
            if type(value) is not bool:
                raise ValueError(f"实体身份字段 {key} 必须是布尔值")
        elif (not isinstance(value, list) or len(value) > 32
              or any(not isinstance(item, str) or not 1 <= len(item) <= 96
                     or not item.isprintable() or item != item.strip()
                     or (lists[key] and not lists[key].fullmatch(item)) for item in value)
              or len(value) != len(set(value))):
            raise ValueError(f"实体身份字段 {key} 无效")
    return rule


def default_namespaces():
    return frozenset(key for _, data in contributions("wiki_identity") for key in data.get("namespaces", []))


def normalized_identifier(value, namespaces=None):
    namespace, _, key = str(value or "").strip().casefold().partition(":")
    allowed = default_namespaces() if namespaces is None else namespaces
    if _NAMESPACE.fullmatch(namespace) and namespace in allowed and _VALUE.fullmatch(key):
        return f"{namespace}:{key}"
    return ""


class EntityTypes:
    def __init__(self, types):
        self.labels = {}
        self.rules = {}
        self.aliases = {}
        presets = {}
        for _, profile in contributions("wiki_identity"):
            for kind, rule in profile.get("types", {}).items():
                if kind in presets and presets[kind] != rule:
                    raise ValueError("已安装的实体定义存在冲突")
                presets[kind] = validate_identity(rule)
        for item in types:
            kind = item["type_id"]
            if item.get("status", "approved") != "approved":
                continue
            self.labels[kind] = item.get("display_name") or kind
            schema = item.get("schema") or {}
            rule = (schema.get("extraction") or {}).get("identity")
            if rule is None:
                rule = {} if schema.get("requested_by") else presets.get(kind, {})
            self.rules[kind] = validate_identity(rule)
            for alias in rule.get("aliases", []):
                self.aliases.setdefault(alias, set()).add(kind)

    def resolve(self, kind):
        if kind in self.rules:
            return kind
        matches = self.aliases.get(kind, set())
        if len(matches) > 1:
            raise ValueError(f"实体别名 {kind} 指向多个已批准的类型")
        return next(iter(matches), kind)

    def identifier(self, kind, identifiers):
        names = self.rules[kind].get("namespaces")
        for namespace, value in identifiers.items():
            if isinstance(value, str):
                key = normalized_identifier(f"{namespace.strip()}:{value.strip()}", names)
                if key:
                    return key
        return ""

    def scoped(self, kind):
        return self.rules[kind].get("parent_scoped", False)

    def standalone(self, kind, name, row):
        if row.get("standalone") is not None:
            if type(row["standalone"]) is not bool:
                raise ValueError("standalone 必须是布尔值")
            return row["standalone"]
        rule = self.rules[kind]
        return (name.casefold() not in {v.casefold() for v in rule.get("parent_names", [])}
                and (not rule.get("reference_required")
                     or (isinstance(row.get("reference"), str) and bool(row["reference"].strip()))))


@lru_cache(maxsize=1)
def _classifiers():
    # Expressions are shipped, audited installation data only. The evidence
    # record can select a profile, never provide an expression or executable.
    return {
        name: (frozenset(data.get("legacy_kinds", ())), frozenset(data.get("common_terms", ())),
               [(row["type"], re.compile(row["pattern"])) for row in data.get("types", ())])
        for name, data in contributions("evidence_entities")
    }


def evidence_profile(record):
    source = record.metadata.get("entity_profile")
    matches = [(terms, matchers) for name, (legacy, terms, matchers) in _classifiers().items()
               if name == source or (source is None and record.kind in legacy)]
    return matches[0] if len(matches) == 1 else (frozenset(), ())


def entity_label(text, matchers):
    return next((kind for kind, pattern in matchers if pattern.search(text[:512])), "entity")
