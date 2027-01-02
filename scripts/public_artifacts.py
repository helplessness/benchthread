"""Read-only public release inspection. Never extract user-supplied archives."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import tarfile
import unicodedata
import zipfile

if __package__:
    from . import public_policy as policy
else:
    import public_policy as policy

MAX_FILE = 64 * 1024**2
MAX_BYTES = 768 * 1024**2
MAX_MEMBERS = 50000
MAX_DEPTH = 3
OKHTTP_SUFFIXES = "9af43e9995ec749e7a30eec4e5a87770d7e2027847084a07cca82060eff0c791"
# The package lock includes third-party CLI examples and validator test vectors.
# A dependency update or a different path invalidates the approval.
ELECTRON_EXAMPLES = {
    "dotenv/README-es.md": "61bcfad52e651f2c3255751769efc7e682b0422a068628f98398ae642aabbd1b",
    "miniflare/dist/src/index.js": "5f2b2d7ae48926eb58fe97eefb5f745737a5d57afd2c5afd276451c79967f8f4",
    "wrangler/wrangler-dist/cli.js": "44019762d6ed9e310229889753329e97712324c4be68596d6e7f6d2401c04ae7",
    "zod/src/v4/classic/tests/string.test.ts": "04f902a3638ff3c33f78ee3dacba72a1a9e87034f00d8eded5f65acf2adc0f3a",
    "zod/src/v4/classic/tests/template-literal.test.ts": "53fca223d08bdfff44d0cf7a614b329ae6115ae6e27a215691e0dbf41a9c9e19",
    "zod/src/v4/mini/tests/string.test.ts": "f4ebdab74387516508d0ce96a56979fe06af7e2425dccc13d34c0a229ba3a050",
}


class Rejected(ValueError):
    """Stable reasons only. Never include file contents or an untrusted member name."""


def require(ok, reason: str) -> None:
    if not ok:
        raise Rejected(reason)


def canonical(name: str) -> str:
    require(name and all(c.isprintable() for c in name) and "\\" not in name and ":" not in name
            and not name.startswith("/") and all(p not in ("", ".", "..") for p in name.split("/")),
            "invalid-path")
    return unicodedata.normalize("NFC", name)


def _package_allowed(name: str, kind: str) -> bool:
    if kind == "npm":
        return name in {"package/package.json", "package/README.md", "package/LICENSE"} or name.startswith("package/dist/")
    if kind not in ("wheel", "sdist"):
        return True
    if name == "tcode.py" or name.startswith(("tcode_agent/", "plugins/paper_research_workflow/",
                        "packages/artifact-sdk/src/tcode_artifacts/")):
        return True
    if kind == "wheel":
        return bool(re.fullmatch(r"tcode_agent-[\w.]+\.dist-info/[^/]+(?:/LICENSE)?", name))
    return name in {"LICENSE", "README.md", "VERSION", "MANIFEST.in", "pyproject.toml", "scripts/skill_build.py",
                    "PKG-INFO", "setup.cfg"} or name.startswith("tcode_agent.egg-info/")


def safe_label(name: str) -> str:
    # Prevent command injection through workflow annotations and secret-bearing filenames.
    if len(name) > 220 or "::" in name or not all(c.isprintable() for c in name) or next(
            policy.markers(name.encode(errors="replace")), None):
        return "[redacted-path]"
    return name


def _files(root: Path, *, allow_internal_links: bool):
    """Unlike rglob, fail closed on unreadable subtrees. Do not follow links."""
    def fail(error):
        raise error

    real = root.resolve()
    require(root.is_dir() and not root.is_symlink(), "missing-directory")
    for directory, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        for key in dirs + files:
            path = Path(directory) / key
            if path.is_symlink():
                require(allow_internal_links and path.resolve(strict=True).is_relative_to(real), "link-in-release")
            elif not path.is_dir():
                require(path.is_file(), "invalid-release-file")
                yield path


@dataclass
class Scan:
    files: int = 0
    size: int = 0
    findings: list[tuple[str, str, int]] = field(default_factory=list)
    _seen: set[tuple[str, str]] = field(default_factory=set)

    def reject(self, label: str, reason: str, line: int = 0) -> None:
        if len(self.findings) < 50:
            self.findings.append((safe_label(label), reason, line))

    def finish(self) -> None:
        if self.findings:
            raise Rejected("\n".join(f"{reason}  {name}" + (f"  line {line}" if line else "")
                                     for name, reason, line in self.findings))

    def inspect(self, name: str, data: bytes, *, kind="", depth=0, label="") -> None:
        name = canonical(name)
        label = label or name
        self.files += 1
        self.size += len(data)
        require(len(data) <= MAX_FILE and self.files <= MAX_MEMBERS and self.size <= MAX_BYTES, "scan-limit")
        if not _package_allowed(name, kind):
            self.reject(label, "unlisted-package-file")
        digest = hashlib.sha256(data).hexdigest()
        issue = policy.path_rule(name, data)
        # A single pinned, compressed public-suffix list from the Android HTTP library.
        if kind == "apk" and name == "okhttp3/internal/publicsuffix/publicsuffixes.gz" and digest == OKHTTP_SUFFIXES:
            issue = None
        if issue:
            self.reject(label, issue)
        # Repeated assets (web build, fixtures, identical blobs in a push) need one content pass.
        pin = name if name in policy.TEST_MARKERS else ""
        key = (pin, digest)
        if key in self._seen:
            return
        self._seen.add(key)
        if data.startswith(b"PK\x03\x04") or name.casefold().endswith((".zip", ".jar", ".apk", ".aab", ".whl")):
            require(depth < MAX_DEPTH, "nested-archive-depth")
            self._zip(io.BytesIO(data), "nested", depth+1, label + "!")
            return
        if data.startswith(b"version https://git-lfs.github.com/spec/"):
            self.reject(label, "unverified-lfs-object")
        for rule, line in policy.content_issues(name, data, digest=digest):
            self.reject(label, rule, line)

    def _members(self, entries, kind: str, depth: int, label: str) -> None:
        seen = set()
        count = 0
        for raw_name, size, directory, opener in entries:
            name = canonical(raw_name)
            # AAPT2 deliberately generates case-distinct resource IDs. Assets and all
            # other formats must remain unambiguous on case-insensitive systems.
            normalized = name if kind == "apk" and name.startswith("res/") else name.casefold()
            require(normalized not in seen, "duplicate-entry")
            seen.add(normalized)
            require(len(seen) <= MAX_MEMBERS, "too-many-members")
            if directory:
                require(size == 0, "nonempty-directory-entry")
                continue
            count += 1
            require(0 <= size <= MAX_FILE and self.size + size <= MAX_BYTES, "archive-size")
            with closing(opener()) as stream:
                data = stream.read(size+1)
            require(len(data) == size, "archive-length")
            if kind in ("source", "sdist"):
                if count == 1:
                    prefix = name.split("/")[0] + "/"
                require(name.startswith(prefix) and not policy.path_rule(prefix + "item", b""),
                        "expected-single-root")
                name = name[len(prefix):]
            self.inspect(name, data, kind=kind, depth=depth, label=label + name)
        require(count, "empty-archive")

    def _zip(self, src, kind: str, depth: int = 0, label: str = "") -> None:
        def members(archive):
            for row in archive.infolist():
                mode = stat.S_IFMT(row.external_attr >> 16)
                require(row.orig_filename == row.filename and not row.flag_bits & 1
                        and mode in (0, stat.S_IFDIR if row.is_dir() else stat.S_IFREG),
                        "invalid-zip-member")
                yield row.filename.removesuffix("/"), row.file_size, row.is_dir(), lambda: archive.open(row)
        with zipfile.ZipFile(src) as archive:
            self._members(members(archive), kind, depth, label)

    def archive(self, path: Path, kind="") -> None:
        """source = prefixed git archive, bundle = unprefixed zip/tar, wheel/sdist/npm = published formats."""
        require(path.is_file() and not path.is_symlink(), "archive-not-regular")
        if zipfile.is_zipfile(path):
            require(kind not in {"sdist", "npm"}, "unexpected-package-format")
            self._zip(path, kind)
            return
        require(kind not in {"wheel", "apk"}, "expected-zip")
        with tarfile.open(path, "r|*") as archive:
            def members():
                for row in archive:
                    require((row.isdir() or row.isfile()) and not row.issparse(), "invalid-tar-member")
                    yield row.name, row.size, row.isdir(), lambda: archive.extractfile(row)
            self._members(members(), kind, 0, "")

    def directory(self, root: Path, prefix="") -> None:
        before = self.files
        for path in _files(root, allow_internal_links=False):
            require(path.stat().st_size <= MAX_FILE, "invalid-release-file")
            self.inspect(prefix + path.relative_to(root).as_posix(), path.read_bytes())
        require(self.files > before, "empty-release")

    def desktop(self, root: Path) -> None:
        """Check first-party PyInstaller data, plus the Electron application archive if present."""
        resources = root / "Contents/Resources"
        backend = resources / "backend" if resources.is_dir() else root
        internal = backend / "_internal"
        require(not any(p.is_symlink() for p in (root, root / "Contents", resources, backend, internal)),
                "linked-resources")
        for name in ("tcode_agent", "plugins", ".tcode", "packages", "plugin-worker-sdk", "scripts", "config"):
            self.directory(internal / name, name + "/")
        if resources.is_dir():
            asar = resources / "app.asar"
            require(asar.is_file() and not asar.is_symlink(), "missing-asar")
            self._asar(asar)
        # PyInstaller and bundled Python may contain symlinks and native dependencies.
        # Stream the exclusion marker through every other file, not just the final UI.
        for file in _files(root, allow_internal_links=True):
            label = canonical(file.relative_to(root).as_posix())
            if file == internal / "certifi" / "cacert.pem":
                # certifi is a public CA bundle. Require certificate blocks only.
                require(file.stat().st_size <= MAX_FILE, "oversized-ca-bundle")
                pem = file.read_bytes()
                blocks = re.sub(rb"(?m)^#[^\n]*$", b"", pem)
                remaining = re.sub(rb"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----",
                                   b"", blocks)
                require(b"BEGIN CERTIFICATE" in blocks and not remaining.strip(), "invalid-ca-bundle")
                for rule, line in policy.content_issues(label, pem):
                    self.reject(label, rule, line)
            elif policy.path_rule(label, b"") == "local-config" and not label.endswith((".pyc", ".pyo")):
                self.reject(label, "local-config")
            with file.open("rb") as stream:
                self._marker(stream, label)

    def _asar(self, path: Path) -> None:
        """Inspect actual packaged files separately. Embedded NULs must not mask JS strings."""
        def unique(pairs):
            result = dict(pairs)
            require(len(pairs) == len(result), "duplicate-asar-key")
            return result

        def walk(files, prefix="", depth=0):
            require(depth <= 64 and isinstance(files, dict), "invalid-asar-directory")
            for part, node in files.items():
                require("/" not in part and isinstance(node, dict), "invalid-asar-node")
                key = canonical(prefix + part)
                if "files" in node:
                    yield from walk(node["files"], key + "/", depth + 1)
                else:
                    require("link" not in node, "unsupported-asar-link")
                    yield key, node

        size = path.stat().st_size
        require(16 <= size <= MAX_BYTES, "invalid-asar-size")
        with path.open("rb") as stream:
            pickle_size, header, payload, length = struct.unpack("<4I", stream.read(16))
            require(pickle_size == 4 and 8 <= header <= MAX_FILE and payload + 4 == header
                    and 0 <= header - 8 - length < 4, "invalid-asar-header")
            tree = json.loads(stream.read(length), object_pairs_hook=unique)
            start = 8 + header
            cursor = start
            for name, node in walk(tree["files"]):
                count = node["size"]
                require(isinstance(count, int) and 0 <= count <= MAX_BYTES, "invalid-asar-file")
                if node.get("unpacked"):
                    unpacked = path.with_suffix(".asar.unpacked") / name
                    require(unpacked.resolve() == path.parent.resolve() / "app.asar.unpacked" / name
                            and unpacked.is_file() and not unpacked.is_symlink()
                            and unpacked.stat().st_size == count, "invalid-unpacked-resource")
                    if not name.endswith((".cjs", ".mjs", ".json", ".js", ".txt")):
                        continue
                    require(count <= MAX_FILE, "oversized-asar-text")
                    data = unpacked.read_bytes()
                else:
                    require(count <= MAX_FILE and int(node["offset"]) + start == cursor, "invalid-asar-offset")
                    stream.seek(cursor)
                    data = stream.read(count)
                    require(len(data) == count, "truncated-asar")
                    cursor += count
                if name.startswith("node_modules/"):
                    dep = name.removeprefix("node_modules/")
                    if ELECTRON_EXAMPLES.get(dep) == hashlib.sha256(data).hexdigest():
                        continue
                    name = "dependencies/" + dep
                self.inspect(name, data, label="app.asar!" + name)
            require(cursor == size, "unexamined-asar-data")

    def _marker(self, stream, label: str) -> None:
        if policy.path_rule(label, b"") == "private-round":
            self.reject(label, "private-round")
        tail = b""
        digest = hashlib.sha256()
        while chunk := stream.read(1024**2):
            if digest is not None:
                # All retired sources are smaller than 64 KiB. Avoid hashing
                # multi-gigabyte platform binaries twice.
                if len(chunk) > 65536:
                    digest = None
                else:
                    digest.update(chunk)
            if policy.CANARY in tail + chunk:
                self.reject(label, "exclusion-marker")
                return
            tail = chunk[-len(policy.CANARY):]
        if digest is not None and (rule := policy.private_copy_rule(digest.hexdigest())):
            self.reject(label, rule)

    def docker_save(self, path: Path) -> int:
        """Read docker save, including removed files in lower layers. Do not run the image."""
        layers = 0
        with tarfile.open(path, "r:*") as archive:
            entries = {m.name: m for m in archive.getmembers()}
            require(len(entries) == len(archive.getmembers()), "duplicate-image-entry")

            def entry(name: str):
                m = entries.get(canonical(name))
                require(m and m.isfile() and not m.issparse(), "invalid-image-entry")
                return m

            manifest = entry("manifest.json")
            require(manifest.size <= 1024**2, "oversized-image-manifest")
            images = json.load(archive.extractfile(manifest))
            require(isinstance(images, list) and len(images) == 1, "expected-one-image")
            config = entry(images[0]["Config"])
            require(config.size <= MAX_FILE, "oversized-image-config")
            self.inspect("image-config.json", archive.extractfile(config).read())
            for name in images[0]["Layers"]:
                layers += 1
                with archive.extractfile(entry(name)) as blob, tarfile.open(fileobj=blob, mode="r|*") as layer:
                    for member in layer:
                        if not member.isfile():
                            continue
                        key = member.name.removeprefix("./")
                        # Debian package metadata names contain an architecture suffix.
                        # These records are streamed only and never become filesystem paths.
                        canonical(key.replace(":", "_") if key.startswith("var/lib/dpkg/") else key)
                        label = f"layer-{layers}/{key}"
                        with layer.extractfile(member) as source:
                            if key.startswith(("app/", "config/", "src/")):
                                require(not member.issparse() and member.size <= MAX_FILE, "oversized-app-file")
                                self.inspect(key.removeprefix("app/"), source.read(), label=label)
                            else:
                                self._marker(source, label)
        require(layers, "empty-image")
        return layers
