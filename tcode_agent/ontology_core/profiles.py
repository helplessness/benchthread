"""Compatibility boundaries for ontology releases that require extra validation.

The catalogue and published schemas remain readable without an extension.
Unavailability must never silently downgrade a protected schema to fewer checks.
"""
from __future__ import annotations

import json
from pathlib import Path

COMPAT = json.loads(Path(__file__).with_suffix(".json").read_bytes())
ENTITY_FIELDS = ("key", "type", "label", "quote", "external_ids", "identity_scope", "aliases",
                 *COMPAT["legacy_entity_fields"])


def validation_profile(knowledge):
    matches = [key for key, profile in COMPAT["protected_schemas"].items()
               if set(profile["types"]).intersection(knowledge.types)
               or set(profile["predicates"]).intersection(knowledge.predicates)]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("ambiguous_ontology_validation_profile")
    try:
        from ..plugins.host_extensions import extension

        policy = extension(matches[0])
    except (ImportError, OSError, KeyError) as exc:
        raise ValueError("ontology_validation_unavailable") from exc
    if policy is None:
        raise ValueError("ontology_validation_unavailable")
    return policy


def prompt_version(knowledge):
    policy = validation_profile(knowledge)
    return policy.PROMPT_VERSION if policy else "source-bound-drafts-v1"
