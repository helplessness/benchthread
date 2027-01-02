"""Keep test servers and disposable model gateways on the loopback interface."""

import os

import pytest


@pytest.fixture(autouse=True, scope="session")
def direct_loopback_services():
    # HTTP clients and smoke-test subprocesses use different spellings. A
    # system proxy must never receive their fixture data or credentials.
    names = ("NO_PROXY", "no_proxy")
    hosts = ["127.0.0.1", "::1", "localhost"]
    for name in names:
        hosts.extend(item.strip() for item in os.environ.get(name, "").split(",") if item.strip())
    bypass = ",".join(dict.fromkeys(hosts))
    with pytest.MonkeyPatch.context() as env:
        for name in names:
            env.setenv(name, bypass)
        yield
