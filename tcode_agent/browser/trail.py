"""A bounded record of observed, public navigation in one browser execution loop.

This is not a page cache. It can constrain a return to a visited entry but it
can never supply a control, a form value or a successful observation.
"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

from .sequence import links, one


def same_entry(visit, view):
    return bool(visit and visit["index"] == view.get("history_index")
                and all(visit[key] == view.get(key, "") for key in ("url", "title", "h1")))


class BrowserTrail:
    def __init__(self):
        self.visits: dict[int, dict] = {}
        self.current = None

    def clear(self):
        self.visits.clear()
        self.current = None

    def remember(self, action, view):
        index = view.get("history_index")
        if (type(index) is not int or index < 0 or not view.get("url", "").startswith("https://")
                or len(view["url"]) > 2048 or len(view.get("title", "")) > 250
                or os.getenv("TCODE_BROWSER_HISTORY", "1") == "0"):
            self.clear()
            return
        previous = self.visits.get(self.current)
        if action in ("back", "forward"):
            if (view.get("history_matched") is True and same_entry(self.visits.get(index), view)
                    and self.current is not None and self.current + (-1 if action == "back" else 1) == index):
                self.current = index
            else:
                self.clear()
            return
        if same_entry(previous, view):
            return
        if not previous or index != self.current + 1 or len(self.visits) >= 16:
            self.clear()
        else:
            # A new navigation after going back invalidates the forward stack.
            self.visits = {i: v for i, v in self.visits.items() if i < index}
        self.visits[index] = dict(index=index, url=view["url"], title=view.get("title", ""),
                                  h1=view.get("h1", ""), links={})
        self.current = index

    def target(self, action, view):
        if self.current is None or action not in ("back", "forward"):
            return None
        current = self.visits[self.current]
        dest = self.visits.get(self.current + (-1 if action == "back" else 1))
        if (not dest or not same_entry(current, view)
                or not dest["title"] or dest["url"] == current["url"]
                or urlsplit(dest["url"])[:2] != urlsplit(current["url"])[:2]):
            return None
        return dest

    def remember_targets(self, view, queue):
        """Remember only unique, named destinations from the remaining plan."""
        visit = self.visits.get(self.current)
        if not visit or visit["url"] != view["url"]:
            return
        for item in queue:
            label = item.get("link")
            if not label or label in visit["links"]:
                continue
            row = one(links(view, item))
            if (row and row["text"].strip().casefold() == label.casefold() and len(row["href"]) < 180
                    and urlsplit(row["href"])[:2] == urlsplit(view["url"])[:2]):
                visit["links"][label] = row["href"]

    def expected_href(self, label):
        return (self.visits.get(self.current) or {}).get("links", {}).get(label)


def verified_returns(rows):
    """Reconstruct returns from this report's receipts, without a live page."""
    if not any(row.get("action") in ("back", "forward") for row in rows):
        return True
    trail = BrowserTrail()
    for i, row in enumerate(rows):
        action = row.get("action")
        if action in ("back", "forward"):
            if (not i or row.get("history_matched") is not True or row.get("url_changed") is not True
                    or not same_entry(trail.target(action, rows[i-1]), row)):
                return False
        trail.remember(action, row)
    return True
