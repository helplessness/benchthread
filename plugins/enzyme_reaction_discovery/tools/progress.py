"""Project bounded, selected public card evidence at the source."""
import re


def snippet(value, *, limit):
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def card_progress(result):
    cards, selected = result.get("cards"), result.get("selected_refs")
    if not isinstance(cards, list) or not isinstance(selected, list):
        return []
    updates = []
    for card in cards[:8]:
        if not isinstance(card, dict) or not isinstance(card.get("claims"), list):
            continue
        label = snippet(card.get("display_name"), limit=100)
        for claim in card["claims"][:8]:
            if not isinstance(claim, dict) or claim.get("role") != "evidence" or claim.get("ref") not in selected:
                continue
            statement = snippet(claim.get("statement"), limit=220)
            if not label or not statement or statement.startswith(("{", "[")):
                continue
            statement = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", statement).replace("#", "")
            updates.append({"finding": f"已读到 {label} 的证据片段：{statement}。这些资料的适用范围仍须保留，不能直接升级为本次目标活性证据。", "source_refs": [claim["ref"]], "epistemic_status": "reported"})
            break
    return updates[:2]
