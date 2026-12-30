"""Resolve selected station objects against a tool's declared file fields."""

from __future__ import annotations

from dataclasses import dataclass
import re

from ...protocol.compute import MAX_INPUTS as MAX_SELECTION, file_branches, file_count_bounds


@dataclass(frozen=True)
class Slot:
    key: str
    title: str
    kind: str
    extensions: tuple[str, ...]
    repeated: bool
    minimum: int
    maximum: int
    enforce_extensions: bool

    @property
    def label(self):
        formats = "、".join(self.extensions)
        count = str(self.minimum) if self.minimum == self.maximum else f"{self.minimum}–{self.maximum}"
        return count + " 个" + self.title + (f"（{formats}）" if formats else "")

    def accepts(self, name, kind, manifest=None):
        if kind == "artifact_bundle":
            if self.kind not in {"directory", "file_or_directory"}:
                return False
            if not self.extensions:
                return True
            # The SDK display name says nothing about the bundle's contents.
            # Match every member of this version; never pick a subset silently.
            files = (manifest or {}).get("files")
            return bool(files) and all(
                isinstance(item.get("relative_path"), str)
                and item["relative_path"].lower().endswith(self.extensions)
                for item in files
            )
        return (kind == "artifact" and self.kind in {"file", "file_or_directory"}
                and (not self.extensions or name.lower().endswith(self.extensions)))


def _slot(field, props):
    key = field["pointer"][1:]
    prop = props[key]
    repeated = prop.get("type") == "array"
    base = prop.get("items", {}) if repeated else prop
    ext = prop.get("x-file-extensions", base.get("x-file-extensions"))
    if ext is not None and (not isinstance(ext, list) or not ext or not all(
        isinstance(x, str) and re.fullmatch(r"[.][a-zA-Z0-9.]+", x) for x in ext
    )):
        raise ValueError("invalid extension hint")
    enforce = prop.get("x-enforce-file-extensions", base.get("x-enforce-file-extensions", False))
    if type(enforce) is not bool or (enforce and not ext):
        raise ValueError("invalid file format requirement")
    title = prop.get("title") or {"input_file": "文件", "input_directory": "文件夹"}.get(key, key)
    return Slot(key, str(title)[:72], field["kind"],
                tuple(x.lower() for x in ext or ()), repeated, *file_count_bounds(prop), enforce)


def file_slots(target):
    props = target["input_schema"]["properties"]
    return {f["pointer"][1:]: _slot(f, props) for f in target["files"]}


# Only parse explicit associations in the current user's own words. Never
# treat file content, model arguments or the order of a selection as consent.
_LINK = re.compile(r"作为|用作|对应|选用|使用|用|是|为|[:：=]|\bas\b|\bis\b", re.I)
_BREAK = re.compile(r"[,，;；。\n]|\s+and\s+|[、]|(?:以及|并且|然后)")


def explicit_roles(slots, names, text):
    if not text or not names or len(text) > 32768:
        return {}
    # A correction, denial, or hesitation must not implicitly reuse the
    # attachments from a preceding message.
    if re.search(r"不(?:要|是|用|能|再|作为|提交)|暂[停缓不]|别(?:用|提交|执行)|取消|改成|[?？]|\b(?:not|cancel|stop|instead)\b", text, re.I):
        return {}
    roles = {}
    for slot in slots:
        for label in (slot.title, slot.key):
            roles.setdefault(label.casefold(), set()).add(slot.key)
    associations = {}
    for clause in _BREAK.split(text):
        parts = _LINK.split(clause.strip(), maxsplit=2)
        if len(parts) != 2:
            continue
        left = re.sub(r"^(?:请)?(?:把|将|use\s+)", "", parts[0], flags=re.I)
        left, right = (p.strip(" \t\"'\x60“”‘’「」") for p in (left, parts[1]))
        if (left in names) == (right in names):
            continue
        name, role = (left, right) if left in names else (right, left)
        keys = roles.get(role.casefold(), set())
        if len(keys) != 1 or name in associations:
            return {}
        associations[name] = next(iter(keys))
    return associations if associations.keys() == names.keys() else {}


def file_choices(target, selected, *, text=""):
    """Return exactly one complete binding, or a question. No partial grants.

    The station has already compiled the schema. Only flat references and lists
    are eligible here. A list retains selection order, including in the receipt.
    """
    if not target["files"]:
        return {}, ""
    schema = target["input_schema"]
    props = schema.get("properties")
    if not isinstance(props, dict) or len(target["files"]) > MAX_SELECTION:
        return None
    try:
        by_key = file_slots(target)
        slots = list(by_key.values())
        groups, pairs = file_branches(schema, by_key)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    required = set(schema.get("required", ())) & by_key.keys()
    alternatives = set().union(*(branch for _, group in groups for branch in group))
    if isinstance(selected, dict):
        kinds = {name: item["ref"]["kind"] for name, item in selected.items()}
    else:
        kinds = dict.fromkeys(selected, "artifact")
    choices = {
        slot.key: [name for name, kind in kinds.items()
                   if slot.accepts(name, kind, selected[name].get("manifest") if kind == "artifact_bundle" else None)]
        for slot in slots
    }
    missing = [s.label for s in slots if s.key in required and len(choices[s.key]) < s.minimum]
    for _, group in groups:
        if not any(all(len(choices[k]) >= by_key[k].minimum for k in branch) for branch in group):
            missing.append(" 或 ".join("、".join(by_key[k].label for k in sorted(branch)) for branch in group))
    if missing:
        destination = "，上传时选择「用于计算」" if any(
            not s.extensions and s.kind != "directory" for s in slots if s.key in required | alternatives
        ) else ""
        return {}, ("还需要 " + "、".join(missing) +
                    f"。请用附件按钮添加{destination}，或从本站文件选择，再一起发送。")

    # A declared exclusive choice of scalar or list represents one input
    # role. With a single matching object use the scalar form.
    for operator, group in groups:
        if operator != "oneOf" or len(group) != 2 or any(len(g) != 1 for g in group):
            continue
        a, b = (by_key[next(iter(g))] for g in group)
        if (a.repeated != b.repeated and a.kind == b.kind
                and choices[a.key] == choices[b.key] and len(choices[a.key]) == 1):
            choices[a.key if a.repeated else b.key] = []

    # Untyped optional fields without a declared role must not silently
    # capture another file (or displace one of the required fields).
    eligible = [s for s in slots if s.key in required | alternatives or s.key in pairs or s.extensions
                or (s.title.strip() and s.title != s.key)
                or s.kind == "directory" or not (required or alternatives)]
    options = {name: [s for s in eligible if name in choices[s.key]] for name in kinds}
    order = sorted(kinds, key=lambda name: len(options[name]))
    used = {s.key: set() for s in slots}
    solutions = []
    budget = 4096

    def visit(index):
        nonlocal budget
        budget -= 1
        if budget < 0 or len(solutions) > 1:
            return
        if index == len(order):
            assigned = {k for k, names in used.items() if names}
            if not required <= assigned or any(len(used[k]) < by_key[k].minimum for k in assigned):
                return
            for op, group in groups:
                count = sum(branch <= assigned for branch in group)
                if not count or (op == "oneOf" and count != 1):
                    return
            result = {}
            for slot in slots:
                if used[slot.key]:
                    names = [n for n in kinds if n in used[slot.key]]
                    result[slot.key] = (slot.title, names if slot.repeated else names[0])
            solutions.append(result)
            return
        name = order[index]
        for slot in options[name]:
            group = used[slot.key]
            if len(group) < slot.maximum:
                group.add(name)
                visit(index + 1)
                group.remove(name)
                if len(solutions) > 1 or budget < 0:
                    return

    if len(order) <= MAX_SELECTION:
        visit(0)
    if len(solutions) > 1 or budget < 0:
        # For ambiguous attachments only restrict the original set of options.
        # Repeat the same validation, including kind, cardinality and branches.
        pins = explicit_roles(slots, kinds, text)
        if pins:
            options = {name: [s for s in candidates if s.key == pins[name]]
                       for name, candidates in options.items()}
            solutions.clear()
            budget = 4096
            visit(0)
            if len(solutions) == 1 and budget >= 0:
                return solutions[0], ""
        roles = "、".join(s.title for s in slots if any(s in opts for opts in options.values()))
        return {}, f"请核对{roles or '各项'}对应的附件。直接回复每个文件的用途即可，例如“文件名 是 用途”。尚未提交。"
    if not solutions:
        return {}, "附件用途不明确，请核对选择的文件或目录。尚未提交。"
    return solutions[0], ""
