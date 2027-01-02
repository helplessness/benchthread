"""Bounded newline-delimited JSON-RPC framing, with stdin reserved for ACP alone."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import threading
from collections.abc import AsyncIterator
from typing import BinaryIO

MAX_FRAME = 8 * 1024 * 1024


@contextlib.contextmanager
def _input():
    # Do not let subprocesses, tools or an interactive fallback consume frames.
    with os.fdopen(os.dup(0), "rb", buffering=0) as source, open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
        try:
            yield source
        finally:
            if not source.closed:
                os.dup2(source.fileno(), 0)


async def _blocking_lines(stream: BinaryIO) -> AsyncIterator[bytes]:
    """Regular file redirections and Windows pipes cannot use add_reader."""
    loop = asyncio.get_running_loop()
    while True:
        result = loop.create_future()

        def read(future):
            try:
                line = stream.readline(MAX_FRAME + 1)
            except OSError:
                line = b""
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lambda: None if future.done() else future.set_result(line))

        threading.Thread(target=read, args=(result,), daemon=True).start()
        line = await result
        if not line:
            return
        if len(line) > MAX_FRAME:
            raise ValueError("frame too large")
        yield line


async def lines() -> AsyncIterator[bytes]:
    with _input() as source:
        mode = os.fstat(source.fileno()).st_mode
        if os.name == "nt" or not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            async for line in _blocking_lines(source):
                yield line
            return
        reader = asyncio.StreamReader(limit=MAX_FRAME)
        protocol = asyncio.StreamReaderProtocol(reader)
        was_blocking = os.get_blocking(source.fileno())
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: protocol, os.fdopen(os.dup(source.fileno()), "rb", buffering=0)
        )
        try:
            while line := await reader.readline():
                if len(line) > MAX_FRAME:
                    raise ValueError("frame too large")
                yield line
        finally:
            transport.close()
            os.set_blocking(source.fileno(), was_blocking)


def _invalid_constant(value: str):
    raise ValueError(value)


def decode(line: bytes):
    return json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
