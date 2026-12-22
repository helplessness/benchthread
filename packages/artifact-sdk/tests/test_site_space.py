"""Client tokens can never turn untrusted references into new network destinations."""
import httpx
import pytest

from tcode_artifacts import ArtifactIO
from tcode_artifacts.space import Problem

TOKEN = 'tc1.' + 'a' * 43


def test_application_client_short_lived_and_no_ambient_routes(monkeypatch):
    requests = []
    def handle(req):
        requests.append(req.url)
        assert req.url.host == "one.test"
        assert req.headers["Authorization"] == "Bearer " + TOKEN
        assert "x-artifact-token" not in req.headers
        if req.url.path.endswith("/open"):
            return httpx.Response(200, json={"space_id": "1" * 64, "binding": "2" * 64, "service_id": "lab"})
        return httpx.Response(307, headers={"location": "https://other.test/"})
    monkeypatch.setenv("TMCP_ARTIFACT_SERVICES", '{"lab":{"url":"https://other.test"}}')
    monkeypatch.setenv("TMCP_ARTIFACT_API_TOKEN", "unused")
    with ArtifactIO.site_space("https://one.test", service_id="lab", token=TOKEN,
                               transport=httpx.MockTransport(handle)) as scope:
        assert scope.service == "lab" and scope.exchange is None
        with pytest.raises(Problem):
            scope.call("stat", ref={})
    assert len(requests) == 2


@pytest.mark.parametrize('url,token', [
    ('http://one.test', TOKEN), ('https://user@one.test', TOKEN), ('https://one.test/site', TOKEN),
    ('https://one.test/?x', TOKEN), ('https://one.test/', 'work.' + 'a' * 43), ('https://one.test', ''),
])
def test_application_client_denies_invalid_route_or_credential(url, token):
    with pytest.raises(ValueError):
        ArtifactIO.site_space(url, token=token, service_id="lab", transport=httpx.MockTransport(lambda r: pytest.fail()))
