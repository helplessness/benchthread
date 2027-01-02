"""Standalone file transport; no TCode runtime, TMCP or scheduler dependency."""
from .client import ArtifactIO, direct_tls, is_loopback_url

__all__ = ["ArtifactIO", "direct_tls", "is_loopback_url"]
__version__ = "0.4.0"
