"""Validate a pinned execution root and strict runner proof on either side of a site."""
import hashlib
import math
import re
from urllib.parse import urlsplit


def _bounded_tmpfs(cfg):
    from .runner_policy import _parse_memory_bytes
    path, _, flags = cfg.tmpfs.partition(":")
    items = flags.split(",")
    sizes = [item[5:] for item in items if item.startswith("size=")]
    return (path == "/tmp" and {"nodev", "nosuid"}.issubset(items) and len(sizes) == 1
            and 0 < _parse_memory_bytes(sizes[0]) <= _parse_memory_bytes(cfg.memory))


def validate_runner_at(cfg, base, proof=None):
    from .runner_policy import _parse_memory_bytes
    try:
        url = urlsplit(cfg.runner_url)
        transport = (url.scheme == "https" or url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"})
        if not (url.hostname and transport and url.username is None and url.password is None and
                not url.query and not url.fragment and cfg.workspace_root == base and base.is_dir()):
            return False
        if proof is not None:
            if not (proof.get("policy") == 1 and proof.get("runtime") == "runsc"
                    and proof.get("image") == cfg.image and proof.get("user") == cfg.user
                    and proof.get("tmpfs") == cfg.tmpfs
                    and proof.get("workspace") == hashlib.sha256(str(base).encode()).hexdigest()
                    and 0 < _parse_memory_bytes(cfg.memory) <= proof["memory"]
                    and 0 < _parse_memory_bytes(cfg.shm_size) <= proof["shm"]
                    and 0 < float(cfg.cpus) <= proof["cpus"] and math.isfinite(proof["cpus"])
                    and cfg.pids_limit <= proof["pids"] and cfg.timeout_seconds <= proof["timeout"]
                    and proof["log_bytes"] > 0):
                return False
        return bool(cfg.enabled and cfg.docker_runtime == "runsc" and cfg.require_runner
                    and cfg.runner_url and (cfg.runner_token or cfg.runner_token_file)
                    and cfg.container_workspace == "/workspace" and cfg.read_only
                    and cfg.workspace_snapshots and _bounded_tmpfs(cfg) and not cfg.extra_env and not cfg.static_mounts
                    and cfg.network == "none" and cfg.memory and cfg.memory != "0" and float(cfg.cpus) > 0
                    and cfg.pids_limit > 0 and cfg.timeout_seconds > 0
                    and cfg.user and re.fullmatch(r"[1-9][0-9]*(?::[1-9][0-9]*)?", cfg.user))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False
