"""Test backend for multi-root-desktop-e2e. No personal Trash, accounts or remote files."""
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch


def main():
    home = Path.home().resolve()
    root = home.parent
    if (not root.name.startswith("tcode-isolated-") or os.environ.get("TCODE_DESKTOP_TEST_INSTANCE") != "1"
            or Path(os.environ["TCODE_DESKTOP_RUNTIME"]).resolve() != root / "runtime"
            or home.name != "home" or json.loads((root / "test-instance.json").read_text()).get("isolated") is not True):
        raise RuntimeError("Expected a disposable desktop")
    from tcode_agent.server import desktop_config, desktop_launcher
    from tcode_agent.maintenance.runtime import current
    from tcode_agent.runtime.sandbox import project_network_exec

    prepare = desktop_config.prepare_services
    run = subprocess.run

    def provision(*args, **kwargs):
        prepare(*args, **kwargs)
        subject = "local-" + current().state["instance_id"]
        assert subject == os.environ["TCODE_DEFAULT_USER_ID"]
        service = json.loads((root / "fixture-config/tcode.json").read_bytes())["provider"]["fixture"]
        url = service["options"]["baseURL"].removesuffix("/v1")
        assert url.startswith("http://127.0.0.1:") and url.rsplit(":", 1)[1].isdigit()
        assert "FIXTURE_ARTIFACT_TOKEN" not in os.environ
        os.environ.update(TMCP_ARTIFACT_SERVICE_ID="fixture",
            TMCP_ARTIFACT_SERVICES=json.dumps(dict(fixture=dict(name="fixture", url=url, token_env="FIXTURE_ARTIFACT_TOKEN"))),
            TCODE_ARTIFACT_UPLOAD_ACCESS=json.dumps({"fixture": {"local": [subject]}}))

    def isolated_command(argv, *args, **kwargs):
        if isinstance(argv, list) and argv[:1] == ["/usr/bin/trash"]:
            source = (Path(kwargs["cwd"]) / argv[1]).resolve()
            if not source.samefile(root / "reports/shortcut-check.txt"):
                raise RuntimeError("Unexpected trash target")
            source.rename(root / "test-trash.txt")
            return subprocess.CompletedProcess(argv, 0)
        return run(argv, *args, **kwargs)

    with (
        patch.object(desktop_config, "prepare_services", provision),
        patch.object(subprocess, "run", isolated_command),
        patch.object(project_network_exec, "authorized_https_proxy",
                     side_effect=AssertionError("Network reached after revocation")) as network,
    ):
        desktop_launcher.main()
        network.assert_not_called()


if __name__ == "__main__":
    main()
