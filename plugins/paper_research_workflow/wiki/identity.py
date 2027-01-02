"""Stable Wiki identities shared by document and configured extraction."""

import hashlib
import unicodedata

from tcode_agent.evidence.entity_profiles import normalized_identifier


def entity_key(kind: str, name: str, *, doc_id: str, identifier: str = "", namespaces=None) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    identifier = normalized_identifier(identifier, namespaces)
    if identifier:
        identity = ("identifier", identifier)
    else:
        identity = ("document", doc_id, normalized)
    digest = hashlib.sha256("\0".join((kind, *identity)).encode()).hexdigest()[:32]
    return f"{kind}:entity:{digest}"
