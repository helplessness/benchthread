#!/usr/bin/env python3
"""Install checkout-local pre-commit / pre-push public release checks. Never replace existing hooks."""
import argparse
import os
from pathlib import Path
import shlex
import subprocess


def hooks():
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    root = Path(git("rev-parse", "--show-toplevel")).resolve()
    main = Path(git("rev-parse", "--git-common-dir")).resolve()
    if main != root / ".git" or not (root / "scripts/public_release.py").is_file():
        raise SystemExit("Install from a primary checkout containing scripts/public_release.py.")
    if subprocess.run(["git", "config", "--get", "core.hooksPath"], capture_output=True).returncode != 1:
        raise SystemExit("Existing hooksPath preserved. Chain the public checks in your own hooks.")
    directory = main / "hooks"
    if directory.is_symlink():
        raise SystemExit("Refusing a linked hooks directory.")
    for filename, arguments in (("pre-commit", "--staged"), ("pre-push", '--pre-push "$1"')):
        script = f"""#!/bin/sh
# BenchThread public release check, primary checkout only.
set -eu
[ "$(git rev-parse --show-toplevel)" = {shlex.quote(str(root))} ] || exit 0
exec python3 -B -E -s scripts/public_release.py {arguments}
"""
        yield directory / filename, script.encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uninstall", action="store_true", help="remove only unchanged hooks installed here")
    args = parser.parse_args()
    plan = list(hooks())
    for path, content in plan:
        if path.is_symlink() or (path.exists() and (
                not path.is_file() or path.read_bytes() != content or not os.access(path, os.X_OK))):
            raise SystemExit(f"Existing {path.name} preserved. No hooks changed.")
    created = []
    try:
        for path, content in plan:
            if args.uninstall:
                if path.exists() and path.read_bytes() == content:
                    path.unlink()
            elif not path.exists():
                path.parent.mkdir(exist_ok=True)
                with path.open("xb") as f:
                    created.append(path)
                    f.write(content)
                path.chmod(0o755)
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    print("Public checks uninstalled." if args.uninstall else "Public pre-commit and pre-push checks installed.")


if __name__ == "__main__":
    main()
