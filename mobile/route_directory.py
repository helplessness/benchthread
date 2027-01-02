"""Optional, single-operator Quick Tunnel address lookup. No proxy, sessions or user data."""
from __future__ import annotations

import hmac
import json
import os
import re
import time

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

TTL_SECONDS = 125


def directory(token: str, *, clock=time.monotonic):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Use a strong, dedicated route publisher token")
    items: dict[str, tuple[float,str]] = {}

    async def locate(request: Request):
        headers = {"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"}
        failure = JSONResponse({}, status_code=404, headers=headers)
        key = request.path_params["key"]
        if request.scope["query_string"] or not re.fullmatch("[0-9a-f]{32}", key):
            return failure
        now = clock()
        for old, (expiry, _) in list(items.items()):
            if expiry <= now:
                items.pop(old, None)
        if request.method == "PUT":
            values = request.headers.getlist("authorization")
            if (len(values) != 1 or not values[0].isascii() or
                    not hmac.compare_digest(values[0], "Bearer " + token)):
                return failure
            body = bytearray()
            async for part in request.stream():
                if len(part)+len(body)>512:
                    return failure
                body.extend(part)
            try:
                doc = json.loads(body)
            except (ValueError, RecursionError):
                return failure
            if not isinstance(doc,dict) or set(doc)!={"origin"} or not isinstance(doc["origin"],str):
                return failure
            if not re.fullmatch(r"https://[a-z0-9-]{1,63}\.trycloudflare\.com", doc["origin"]):
                return failure
            if len(items)>=512 and key not in items:
                return JSONResponse({},status_code=429,headers=headers)
            items[key] = (now+TTL_SECONDS,doc["origin"])
        if key not in items:
            return failure
        return JSONResponse({"origin":items[key][1]},headers=headers)
    async def check(request: Request):
        values = request.headers.getlist("authorization")
        ok = (not request.scope["query_string"] and len(values) == 1 and values[0].isascii()
              and hmac.compare_digest(values[0], "Bearer " + token))
        return JSONResponse({"protocol": "route-v1"} if ok else {}, status_code=200 if ok else 404,
                            headers={"Cache-Control": "no-store"})

    return Starlette(routes=[Route("/v1/routes/{key}", locate, methods=["GET","PUT"]),
                             Route("/v1/check", check, methods=["POST"])])


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(directory(os.environ["BT_ROUTE_PUBLISH_TOKEN"]), host="127.0.0.1", port=19241,
                access_log=False, proxy_headers=False, limit_concurrency=32)
