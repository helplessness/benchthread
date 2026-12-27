"""Keep the Web listener responsive when its access log stream stalls."""
from __future__ import annotations

import logging
from queue import Queue
from threading import Thread


class SiteAccessHandler(logging.Handler):
    """Only for Uvicorn's informational access lines, never audit or application logs."""

    def __init__(self, stream, capacity=2048):
        super().__init__()
        self._stream = stream
        # Handler.handle serializes producers. Reserve one slot for the stop marker.
        self._lines = Queue(maxsize=capacity + 1)
        self._dropped = 0
        self._writer = Thread(target=self._write, daemon=True, name="site-access-log")
        self._writer.start()

    def emit(self, record):
        if self._closed:
            return
        if self._lines.qsize() >= self._lines.maxsize - 1:
            self._dropped += 1
            return
        try:
            # Keep the original filters and formatter. Never queue request objects.
            self._lines.put_nowait((self.format(record), self._dropped))
            self._dropped = 0
        except Exception:
            self.handleError(record)

    def _write(self):
        while True:
            line, dropped = self._lines.get()
            try:
                if dropped:
                    self._stream.write(f"WARNING: site access log backlog dropped={dropped}\n")
                if line is not None:
                    self._stream.write(line + "\n")
                self._stream.flush()
            except (OSError, ValueError):
                # As with a failed StreamHandler, do not log recursively.
                pass
            if line is None:
                return

    def close(self):
        with self.lock:
            if self._closed:
                return
            self._lines.put_nowait((None, self._dropped))
            super().close()
        self._writer.join(timeout=2)
