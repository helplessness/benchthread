"""Stable Wiki identities shared by document and configured extraction."""

import hashlib
import re
import unicodedata


def entity_key(kind: str, name: str, *, doc_id: str, identifier: str = "") -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    identifier = identifier.strip().casefold()
    if re.fullmatch(r"(?:chebi|pubchem|uniprot|genbank|pdb):[a-z0-9._-]{1,32}", identifier):
        identity = ("identifier", identifier)
    else:
        identity = ("document", doc_id, normalized)
    digest = hashlib.sha256("\0".join((kind, *identity)).encode()).hexdigest()[:32]
    return f"{kind}:entity:{digest}"
