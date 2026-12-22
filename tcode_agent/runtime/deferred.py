"""Resolve process services only after a launcher has selected their storage."""

from __future__ import annotations

import os
from threading import RLock
from typing import Callable, TypeVar, cast

T = TypeVar("T")


def deferred(factory: Callable[[], T]) -> T:
    """Keep existing method-based interfaces and serialize first use."""
    lock = RLock()
    instances: dict[tuple[int, str, str, str], T] = {}

    class Service:
        def __getattr__(self, name):
            key = (os.getpid(), os.getenv("TCODE_WORKDIR") or os.getcwd(),
                   os.getenv("TCODE_AGENT_GATEWAY_DB", ""), os.getenv("TCODE_SITE_PROFILE", "full"))
            with lock:
                if key not in instances:
                    instances[key] = factory()
                return getattr(instances[key], name)

    return cast(T, Service())
