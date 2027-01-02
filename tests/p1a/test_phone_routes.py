"""A lookup result is only a route hint, never a grant or a host proxy."""
import asyncio

import httpx

from mobile.route_directory import directory
from tcode_agent.server.mobile.access import secret


def test_directory_scoped_write_expiry_and_route_only():
    async def exercise():
        clock = [100.]
        token = secret()
        app = directory(token, clock=lambda: clock[0])
        path = "/v1/routes/" + "a"*32
        origin = "https://app-preview.trycloudflare.com"
        auth = {"Authorization": "Bearer " + token}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="https://directory.example.test") as c:
            assert (await c.put(path, json={"origin": origin})).status_code == 404
            assert (await c.put(path, headers=auth, content=b"x"*513)).status_code == 404
            for body in ({"origin":origin, "device":"secret"}, {"origin":origin+"/"},
                         {"origin":"https://127.0.0.1"}, {"origin":"http://a.trycloudflare.com"},
                         {"origin":"https://a.trycloudflare.com.bad.test"}):
                assert (await c.put(path, headers=auth, json=body)).status_code == 404
            assert (await c.get(path)).status_code == 404
            for value in (origin, "https://demo-after-restart.trycloudflare.com"):
                resp = await c.put(path, headers=auth, json={"origin":value})
                assert resp.status_code == 200
                hint = await c.get(path)
                assert hint.json() == {"origin":value}
                assert hint.headers["cache-control"] == "no-store"
                assert (await c.get(path+"?extra=1")).status_code == 404
                assert (await c.get(path[:-1]+"b")).status_code == 404
            clock[0] += 126
            assert (await c.get(path)).status_code == 404
    asyncio.run(exercise())
