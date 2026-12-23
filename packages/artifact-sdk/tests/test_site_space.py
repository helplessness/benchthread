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


def test_private_station_trust_is_per_route_and_per_client(monkeypatch):
    import ssl
    from pathlib import Path
    import certifi
    from tcode_artifacts.station import StationTasks

    pem = Path(certifi.where()).read_text()
    ca = '-----BEGIN CERTIFICATE-----' + pem.split('-----BEGIN CERTIFICATE-----', 1)[1].split(
        '-----END CERTIFICATE-----', 1)[0] + '-----END CERTIFICATE-----'
    make = lambda origin, **kw: StationTasks(origin, 'test-key', 'demo', 'lab', **kw)
    site = 'https://10.1.2.3:8000'
    for invalid in ('', False, '-----BEGIN CERTIFICATE-----bad-----END CERTIFICATE-----'):
        with pytest.raises(Problem, match='invalid_station_ca'):
            make(site, ca_pem=invalid)
    with pytest.raises(Problem, match='invalid_station_ca'):
        make('http://127.0.0.1', ca_pem=ca)
    with pytest.raises(Problem, match='invalid_station_ca'):
        make(site, ca_pem=ca, transport=object())
    station = make(site, ca_pem=ca)
    assert station._tls.check_hostname and station._tls.verify_mode == ssl.CERT_REQUIRED
    assert station._tls.cert_store_stats()['x509_ca'] == 1
    assert make(site)._transport() is None
    seen = []
    def pool(**args):
        seen.append(args)
        return object()
    monkeypatch.setattr(httpx, 'HTTPTransport', pool)
    assert station._transport() is not station._transport()
    assert seen == [dict(verify=station._tls, trust_env=False)] * 2
