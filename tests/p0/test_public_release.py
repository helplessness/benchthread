"""Isolated release boundary checks. No application, network or actual credentials."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import public_artifacts as artifacts
from scripts import public_policy as policy
from scripts import public_release as release

ROOT = Path(__file__).resolve().parents[2]
FLAG = b"BENCHTHREAD_" + b"DO_NOT_DISTRIBUTE_" + b"unit"
FAKE = b"gh" + b"p_" + b"Q5w6" * 10


def tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for key, value in entries:
            row = tarfile.TarInfo(key)
            row.size = len(value)
            archive.addfile(row, io.BytesIO(value))
    return buf.getvalue()


def zipped(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buf.getvalue()


def asar(name, data):
    header = json.dumps({"files": {name: {"size": len(data), "offset": "0"}}}).encode()
    payload = header + b"\0" * (-len(header) % 4)
    return struct.pack("<4I", 4, len(payload)+8, len(payload)+4, len(header)) + payload + data


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.artifact = self.root / "package"

    def check(self, payload, kind, expected=None):
        self.artifact.write_bytes(payload)

        def inspect():
            scan = artifacts.Scan()
            scan.archive(self.artifact, kind)
            scan.finish()

        if expected:
            self.assertRaisesRegex(artifacts.Rejected, expected, inspect)
        else:
            inspect()


class Objects(Scratch):
    def setUp(self):
        super().setUp()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", HOME=str(self.root))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "test@example.invalid")
        self.sample = self.root / "input.txt"
        self.commit(b"public")

    def command(self, *args, success=True, stdin=b"", cwd=None):
        result = subprocess.run(args, cwd=cwd or self.root, env=self.env, capture_output=True,
                                timeout=30, input=stdin)
        out = result.stdout + result.stderr
        self.assertNotIn(FAKE, out)
        self.assertNotIn(FLAG, out)
        self.assertEqual(result.returncode == 0, success, out[:250])
        return out

    def git(self, *args, **kwargs):
        return self.command("git", *args, **kwargs)

    def commit(self, data):
        self.sample.write_bytes(data)
        self.git("add", "input.txt")
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD").strip().decode()

    def cli(self, *args, **kwargs):
        return self.command(sys.executable, "-B", ROOT / "scripts/public_release.py", *args, **kwargs)

    def test_index_not_working_copy(self):
        self.sample.write_bytes(b"header\n" + FAKE)
        self.git("add", ".")
        self.sample.write_bytes(b"working")
        self.assertIn(b"line 2", self.cli("--staged", success=False))
        self.cli("--worktree")
        self.git("add", ".")
        self.sample.write_bytes(FLAG)
        self.cli("--staged")
        self.cli("--worktree", success=False)
        self.git("rm", "-fq", "input.txt")
        self.cli("--staged")

    def test_intermediate_commits_before_push(self):
        start = self.git("rev-parse", "HEAD").strip().decode()
        self.commit(FLAG)
        end = self.commit(b"clean")
        self.cli("--tree", end)
        self.assertIn(b"exclusion-marker", self.cli("--tree", end, "--since", start, success=False))
        for previous in (start, "0"*40):
            line = f"refs/heads/main {end} refs/heads/main {previous}\n".encode()
            self.assertIn(b"exclusion-marker", self.cli("--pre-push", "origin", stdin=line, success=False))
        self.cli("--pre-push", "origin", stdin=f"(delete) {'0'*40} refs/heads/x {end}\n".encode())

    def test_history_review_cannot_authorize_a_reused_blob(self):
        start = self.git("rev-parse", "HEAD").strip().decode()
        reviewed = self.commit(FAKE)
        clean = self.commit(b"clean")
        repeated = self.commit(FAKE)
        end = self.commit(b"clean again")
        name = self.sample.name
        digest = hashlib.sha256(FAKE).hexdigest()
        pins = {(reviewed, name): (digest, "credential-format", 1)}
        with (patch.object(release, "GIT", [*release.GIT, "-C", str(self.root)]),
              patch.object(release, "GIT_ENV", self.env),
              patch.object(release, "REVIEWED_HISTORY", pins)):
            old = list(release.history(clean, ["^" + start]))
            later = list(release.history(end, ["^" + clean]))
            scan = artifacts.Scan()
            release.git_scan(scan, old)
            scan.finish()
            self.assertEqual(scan.size, len(FAKE) + len(b"clean"))
            # One push can contain multiple refs. Test both cache orderings.
            for entries in (old + later, later + old, old + list(release.tree(reviewed)),
                            old + list(release.tree(repeated))):
                check = artifacts.Scan()
                release.git_scan(check, entries)
                self.assertEqual(check.findings, [(name, "credential-format", 1)])
            self.artifact.write_bytes(tar([("release/" + name, FAKE)]))
            scan.archive(self.artifact, "source")
            with self.assertRaisesRegex(artifacts.Rejected, "credential-format"):
                scan.finish()
            for pin in [("0"*64, "credential-format", 1), (digest, "other", 1),
                        (digest, "credential-format", 2)]:
                pins[reviewed, name] = pin
                with self.assertRaisesRegex(artifacts.Rejected, "credential-format"):
                    check = artifacts.Scan()
                    release.git_scan(check, old)
                    check.finish()

    def test_force_add_and_symlink(self):
        (self.root / ".gitignore").write_text("*.env\n")
        (self.root / "local.env").write_text("placeholder")
        self.cli("--worktree")
        self.git("add", "-f", "local.env")
        self.assertIn(b"local-config", self.cli("--staged", success=False))
        if os.name != "nt":
            (self.root / "linked").symlink_to(self.sample)
            self.git("add", "linked")
            self.assertIn(b"non-regular", self.cli("--staged", success=False))

    def test_local_studies_stay_private_and_public_fixtures_remain_available(self):
        shutil.copyfile(ROOT / ".gitignore", self.root / ".gitignore")
        public = {"tests/test_research_decision.py", "tests/test_research_runtime.py",
                  "evals/research_discovery.py", "evals/graders/research_decision.py"}
        for name in policy.LOCAL_STUDY_FILES | public:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"# fixture\n")
        self.git("add", "-A")
        tracked = set(self.git("ls-files").decode().splitlines())
        self.assertTrue(public <= tracked)
        self.assertFalse(policy.LOCAL_STUDY_FILES & tracked)
        self.cli("--worktree")
        self.git("add", "-f", "evals/research_inquiry_study.py")
        self.assertIn(b"internal-study", self.cli("--staged", success=False))

    @unittest.skipIf(os.name == "nt", "POSIX hooks")
    def test_preserve_existing_hooks_and_linked_checkouts(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("public_release.py", "public_artifacts.py", "public_policy.py"):
            shutil.copyfile(ROOT / "scripts" / name, scripts / name)

        def install(*args, **kw):
            return self.command(sys.executable, "-B", ROOT / "scripts/install_public_hooks.py", *args, **kw)

        self.git("config", "core.hooksPath", "custom")
        install(success=False)
        self.git("config", "--unset", "core.hooksPath")
        hooks = self.root / ".git/hooks"
        hooks.mkdir(exist_ok=True)
        custom = hooks / "pre-push"
        custom.write_bytes(b"existing")
        install(success=False)
        self.assertEqual(custom.read_bytes(), b"existing")
        self.assertFalse((hooks / "pre-commit").exists())
        custom.unlink()
        install()
        install()
        self.sample.write_bytes(FLAG)
        self.git("add", "input.txt")
        self.assertIn(b"exclusion-marker", self.git("commit", "-qm", "bad", success=False))
        other = self.root / "linked"
        self.git("worktree", "add", "-qb", "elsewhere", str(other))
        (other / "input.txt").write_text("safe")
        self.git("commit", "-qam", "independent", cwd=other)
        install("--uninstall")
        self.assertFalse(custom.exists())


class Distribution(Scratch):
    def test_credentials_have_no_blanket_exemption_for_docs_or_tests(self):
        values = [FAKE, FLAG, b"sk" + b"-" + b"y7Zu_"*7, b"----" + b"-BEGIN PRIVATE KEY-----",
                  b"postgresql://" + b"user:" + b"abcdefgh1234" + b"@db.invalid/db",
                  b"token=" + b"zL5N3u.9aDdE", b"Authorization: Be" + b"arer " + b"cB3nY8" * 4,
                  b"BS_ADMIN_" + b"KEY=" + b"c42B3yM8" * 5,
                  b'BS_SITES=' + b'[{"key":"' + b"XLyU0cK4" * 5 + b'"}]',
                  b"Authorization: Si" + b"te " + b"L9p3Gd" * 6,
                  b"Authorization: Oper" + b"ator " + b"C0p2Gd" * 6,
                  ('app_secret=' + '"wG4HcQ7YA0od"').encode("utf-16")]
        for value in values:
            scan = artifacts.Scan()
            scan.inspect("tests/README.md", value)
            self.assertTrue(scan.findings)
            with self.assertRaises(artifacts.Rejected) as err:
                scan.finish()
            self.assertNotIn(value, str(err.exception).encode())
        self.assertEqual(artifacts.safe_label(FAKE.decode()), "[redacted-path]")
        self.assertFalse(list(policy.content_issues("a", b'password="<PASSWORD>"')))

    def test_only_reviewed_examples_and_skills(self):
        bundled = "tcode_agent/skill/bundled/skills/"
        self.assertIsNone(policy.path_rule(bundled + "pdf/SKILL.md", b""))
        self.assertEqual(policy.path_rule(bundled + "unknown/SKILL.md", b""), "unreviewed-skill")
        self.assertEqual(policy.path_rule("tcode_agent/skill/bundled/private.txt", b""), "unreviewed-skill")
        self.assertEqual(policy.path_rule("evals/research_new.py", b""), "unreviewed-study")
        for data in (b"from evals import research_future", b"import evals.core.research_episode",
                     b"    from evals.graders.research_future import grader"):
            self.assertEqual(policy.path_rule("tests/test_future.py", data), "internal-study-import")
        self.assertIsNone(policy.path_rule("tests/test_generic.py", b"from evals.research_discovery import cases"))
        for name in ("credentials.json", ".dev.vars.local", "logs/session.txt", "mcp.json",
                     "backups/config", "plugins/p/knowledge/facts.txt", "plugins/p/workdirs/x",
                     "evals/datasets/other.jsonl", ".tcode/skills/unknown/SKILL.md",
                     "mobile/key.properties", "mobile/signing.keystore", "x.db-wal",
                     "notes.sqlite-journal", "tmcp/tool.py", "vendor/benchthread-services/backend/app.py",
                     *policy.LOCAL_STUDY_FILES):
            self.assertIsNotNone(policy.path_rule(name, b"x"), name)
        for name in policy.SAMPLES:
            self.assertIsNone(policy.path_rule(name, (ROOT / name).read_bytes()), name)
            self.assertEqual(policy.path_rule(name, b"changed"), "sample-changed")
        self.assertIsNone(policy.path_rule("config/examples/local-demo/mcp.json", b"{}"))
        self.assertIsNone(policy.path_rule(".env.example", b""))

    def test_retired_round_assets_never_ship_but_user_mcp_names_are_valid(self):
        self.assertNotIn("boltz-runner", policy.SKILLS[".tcode"])
        for skill in ("foldx-runner", "ligandmpnn-runner", "simulation-runner"):
            self.assertEqual(policy.path_rule(f".tcode/skills/{skill}/SKILL.md", b"x"), "unreviewed-skill")
        self.assertEqual(policy.private_copy_rule(next(iter(policy.PRIVATE_SKILL_MANIFESTS))), "private-skill-copy")
        self.assertEqual(policy.path_rule("app.py", b'importlib.import_module("tmcp.funcdir")'), "private-round-import")
        for name in ("tcode_agent/research/boltz_rounds.py", "addons/Boltz-Runner/SKILL.md",
                     ".tcode/skills/boltz-runner/references/sample.md"):
            self.assertEqual(policy.path_rule(name, b"x"), "private-round")
            self.check(tar([("release/" + name, b"test")]), "source", "private-round")
        self.check(zipped([("tcode_agent/research/boltz_rounds.py", b"")]), "wheel", "private-round")
        self.check(zipped([("extra.zip", zipped([(".tcode/skills/boltz-runner/note.md", b"x")]))]),
                   "bundle", "private-round")
        for data in (b"from .boltz_rounds import run", b"from tmcp.funcdir import extension",
                     b"from ..research import (boltz_rounds as previous,)", b"import sys, tmcp as hidden"):
            self.assertEqual(policy.path_rule("tcode_agent/example.py", data), "private-round-import")
        self.check(zipped([("tcode_agent/client.py", b'name = "boltz-mcp"')]), "wheel")
        self.assertIsNone(policy.path_rule("docs/self-hosting.md", b"boltz-runner"))

    def test_private_round_rejected_in_streamed_platform_files(self):
        scan = artifacts.Scan()
        scan._marker(io.BytesIO(b"unmarked"), "layer-1/tmp/boltz-runner/SKILL.md")
        scan._marker(io.BytesIO(b"unmarked"), "backend/_internal/boltz_rounds.cpython-313.pyc")
        self.assertEqual([item[1] for item in scan.findings], ["private-round", "private-round"])

    def test_packages_and_prefixed_source(self):
        for kind, pack, key in (
            ("source", tar, "release/public.txt"), ("bundle", zipped, "doc.txt"),
            ("wheel", zipped, "tcode_agent/main.py"), ("sdist", tar, "root/README.md"),
            ("npm", tar, "package/dist/main.js"), ("apk", zipped, "assets/public/index.html"),
        ):
            with self.subTest(kind=kind):
                self.check(pack([(key, b"public")]), kind)
                self.check(pack([(key, FLAG)]), kind, "exclusion-marker")
        self.check(tar([("r/a", b"a"), ("q/b", b"b")]), "source", "single-root")
        self.check(zipped([("docs/a.py", b"x")]), "wheel", "unlisted-package-file")
        self.check(tar([("x/tests/s.py", b"x")]), "sdist", "unlisted-package-file")
        self.check(zipped([("res/Q.xml", b"1"), ("res/q.xml", b"2")]), "apk")
        self.check(zipped([("assets/x", b"1"), ("assets/X", b"2")]), "apk", "duplicate")
        self.check(zipped([("okhttp3/internal/publicsuffix/publicsuffixes.gz", b"x")]), "apk", "unreviewed")

    def test_unsafe_and_nested_members(self):
        for name in ("../file", "/etc/abc", "a\\b", "a/../b", "x//y", "C:/file", "z\nz"):
            self.check(tar([(name, b"bad")]), "bundle", "invalid-path")
        self.check(tar([("a", b"v"), ("A", b"w")]), "bundle", "duplicate")
        self.check(zipped([("inner.dat", zipped([("notice", FLAG)]))]), "bundle", "exclusion-marker")
        link = zipfile.ZipInfo("linked")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.check(zipped([(link, b"target")]), "apk", "invalid-zip-member")
        self.check(b"not a zip", "wheel", "expected-zip")
        self.check(tar([]), "bundle", "empty-archive")

    def test_website_and_electron_application(self):
        web = self.root / "web"
        web.mkdir()
        (web / "index.html").write_bytes(FLAG)
        scan = artifacts.Scan()
        scan.directory(web)
        self.assertRaisesRegex(artifacts.Rejected, "exclusion-marker", scan.finish)
        resources = self.root / "Desktop.app/Contents/Resources"
        internal = resources / "backend/_internal"
        for name in ("plugins", "packages", "config", "scripts", "plugin-worker-sdk", "tcode_agent",
                     ".tcode/skills/anatomy"):
            target = internal / name
            target.mkdir(parents=True)
            (target / "sample.md").write_bytes(b"ok")
        archive = resources / "app.asar"
        for content in (b"public", FAKE):
            archive.write_bytes(asar("main.cjs", content))
            scan = artifacts.Scan()
            scan.desktop(self.root / "Desktop.app")
            if content == FAKE:
                self.assertRaisesRegex(artifacts.Rejected, "credential-format", scan.finish)
            else:
                scan.finish()

    def test_container_lower_layers_cannot_be_hidden_by_whiteouts(self):
        for data in (b"ok", FLAG):
            image = [{"Config": "config.json", "Layers": ["base.tar", "delta.tar"]}]
            self.artifact.write_bytes(tar([("manifest.json", json.dumps(image).encode()),
                                           ("config.json", b"{}"), ("base.tar", tar([("tmp/old", data)])),
                                           ("delta.tar", tar([("tmp/.wh.old", b"")]))]))
            scan = artifacts.Scan()
            self.assertEqual(scan.docker_save(self.artifact), 2)
            if data == FLAG:
                self.assertRaisesRegex(artifacts.Rejected, "exclusion-marker", scan.finish)
            else:
                scan.finish()
