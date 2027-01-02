"""One connection's monotonic milestones. Never record a URL, ID, token or message."""
import os
import sys
import time


class Timing:
    def __init__(self):
        self.started = time.monotonic()
        self.events = {}

    def note(self, event):
        if event in self.events:
            return
        ms = round((time.monotonic() - self.started) * 1000)
        self.events[event] = ms
        if os.environ.get("TCODE_MOBILE_DIAGNOSTICS") == "1":
            print(f"[mobile] {event} +{ms}ms", file=sys.stderr, flush=True)
