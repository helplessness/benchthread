"""维护命令：校验中文 Wiki，显式发布新清单；不联网、不构建向量。

python -m plugins.enzyme_reaction_discovery.scripts.enzyme_wiki_manifest
python -m plugins.enzyme_reaction_discovery.scripts.enzyme_wiki_manifest --version 4.0.1 --write
"""
import argparse
import datetime
import hashlib
import json
import re
from contextlib import nullcontext
from pathlib import Path

from jsonschema import Draft202012Validator
from plugins.enzyme_reaction_discovery.tools.markdown_wiki import parse_wiki
from plugins.enzyme_reaction_discovery.tools.wiki_chunks import evidence_fragments
from tcode_agent.atomic_storage import atomic_write_text, file_transaction

PLUGIN = Path(__file__).resolve().parents[1]


def _prepare_manifest(root, version):
    knowledge = root / "knowledge"
    current = json.loads((knowledge / "manifest.json").read_text(encoding="utf-8"))
    if version is not None and not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("knowledge version must be MAJOR.MINOR.PATCH")
    release = version or current["knowledge_version"]
    previous = {e["card_id"]: e for e in current["cards"]}
    validator = Draft202012Validator(json.loads((root / "schemas/knowledge_card.schema.json").read_text()))
    entries, proteins, card_ids, activity_count = [], set(), set(), 0
    for path in sorted((knowledge / "cards").glob("*.md")):
        if path.is_symlink() or not path.resolve().is_relative_to(knowledge / "cards"):
            raise ValueError("Wiki source must be a regular file inside knowledge/cards")
        match = re.fullmatch(r"(ERD-CARD-[0-9]{3,})(?:-[^/]+)?\.md", path.name)
        if not match or match[1] in card_ids:
            raise ValueError(f"invalid or duplicate Wiki filename: {path.name}")
        cid = match[1]
        text = path.read_text(encoding="utf-8")
        sha = hashlib.sha256(text.encode()).hexdigest()
        old = previous.get(cid, {})
        entry = {"card_id": cid, "path": path.relative_to(knowledge).as_posix(),
                 "card_version": old.get("card_version", release) if sha == old.get("sha256") else release,
                 "sha256": sha}
        document = parse_wiki(text, entry)
        activity_count += document["identity"]["identity_level"] == "named_enzyme"
        validator.validate(document)
        list(evidence_fragments(document))  # 发布前检验切片可索引，失败不替换 manifest。
        protein = document["identity"]["enzyme_id"]
        if protein in proteins:
            raise ValueError(f"duplicate enzyme identity: {protein}")
        proteins.add(protein)
        card_ids.add(cid)
        entries.append(entry)
    if not entries:
        raise ValueError("cannot publish an empty Wiki library")
    if list((knowledge / "cards").glob("*.json")):
        raise ValueError("retire legacy JSON outside production knowledge before publishing Markdown")
    changed = entries != current["cards"]
    if changed and release == current["knowledge_version"]:
        raise ValueError("Wiki changed: provide a new --version before publishing")
    result = {**current, "knowledge_version": release, "cards": entries}
    if activity_count:
        result["policy"] = {**current.get("policy", {}), "identity_level": "protein_or_named_enzyme",
                            "enzyme_activity_is_not_protein": True}
    if changed or release != current["knowledge_version"]:
        result["released_at"] = datetime.date.today().isoformat()
    return result, result != current, len(entries) - activity_count


def publish_manifest(plugin=PLUGIN, version=None, *, write=False):
    root = Path(plugin).resolve()
    target = root / "knowledge" / "manifest.json"
    with file_transaction(target) if write else nullcontext():
        manifest, changed, protein_count = _prepare_manifest(root, version)
        if write and changed:
            atomic_write_text(target, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {"valid": True, "changed": changed, "written": bool(write and changed),
            "knowledge_version": manifest["knowledge_version"], "card_count": len(manifest["cards"]),
            "protein_count": protein_count, "enzyme_activity_count": len(manifest["cards"]) - protein_count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version")
    parser.add_argument("--write", action="store_true", help="显式发布；默认只校验")
    args = parser.parse_args()
    print(json.dumps(publish_manifest(version=args.version, write=args.write), ensure_ascii=False))


if __name__ == "__main__":
    main()
