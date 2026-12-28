"""Load the public file client lazily. Never require a site or file service at boot."""
from __future__ import annotations

from importlib import metadata, util
from pathlib import Path
import sys
from threading import RLock

_LOCK = RLock()
VERSION = "0.4.0"


def sdk():
    with _LOCK:
        frozen = getattr(sys, "frozen", False)
        root = Path(sys._MEIPASS).resolve() if frozen else Path(__file__).resolve().parents[1]
        source = root / "packages/artifact-sdk/src/tcode_artifacts/__init__.py"
        package = sys.modules.get("tcode_artifacts")
        if frozen and (not source.is_file() or source.resolve() != source
                       or package is not None and getattr(package, "__file__", None) != str(source)):
            raise ImportError("Missing or mixed desktop file SDK")
        if package is None:
            # Both the checkout and the app wheel carry the identical SDK.
            # Do not search the active user project for executable Python.
            if not source.is_file():
                try:
                    dist = metadata.distribution("tcode-artifact-sdk")
                except metadata.PackageNotFoundError as exc:
                    raise ImportError("File SDK is not installed") from exc
                source = Path(dist.locate_file("tcode_artifacts/__init__.py"))
            if not source.is_file() or source.resolve() != source:
                raise ImportError("Invalid file SDK location")
            spec = util.spec_from_file_location("tcode_artifacts", source)
            package = util.module_from_spec(spec)
            sys.modules[spec.name] = package
            try:
                spec.loader.exec_module(package)
            except BaseException:
                del sys.modules[spec.name]
                raise
        if getattr(package, "__version__", None) != VERSION:
            raise ImportError("File service requires tcode-artifact-sdk " + VERSION)
        return package
