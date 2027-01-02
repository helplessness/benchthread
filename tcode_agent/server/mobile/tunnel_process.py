"""Platform-specific lifetime of a single managed cloudflared process."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import signal
from contextlib import suppress

# The pipe is owned only by the desktop backend. EOF also reaches this watcher
# if the backend crashes. No names, pids supplied by a client or shell
# interpolation. The child receives only the fixed argument vector below.
_SUPERVISE = """
exec 3<&0
"$@" 3<&- </dev/null &
child=$!
( read -r unused <&3; kill -TERM "$child" 2>/dev/null ) &
guard=$!
wait "$child"
result=$?
kill -TERM "$guard" 2>/dev/null
wait "$guard" 2>/dev/null
exit "$result"
"""


def isolated_environment(directory: Path, *, windows: bool):
    # Do not forward proxies, connector tokens, provider keys or user's
    # named tunnel config. Only a fresh empty profile may be consulted.
    home = str(directory)
    env = dict(HOME=home, TMPDIR=home, NO_COLOR="1", TUNNEL_TRANSPORT_PROTOCOL="http2")
    if windows:
        root = os.environ["SystemRoot"]
        env.update(SystemRoot=root, WINDIR=root, PATH=os.path.join(root, "System32"),
                   USERPROFILE=home, APPDATA=home, LOCALAPPDATA=home, TMP=home, TEMP=home)
    else:
        env.update(PATH="/usr/bin:/bin", XDG_CONFIG_HOME=home)
    return env


async def launch(directory, command):
    options = dict(stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                   stderr=asyncio.subprocess.STDOUT, cwd=directory,
                   env=isolated_environment(directory, windows=os.name == "nt"))
    if os.name == "nt":
        # The existing job runner assigns the bootstrap to a non-inheritable
        # kill-on-close Job Object before letting it run the command.
        from ...runtime.windows_process import start_windows_process
        return await start_windows_process([str(s) for s in command], may_start=lambda: True, **options)
    return await asyncio.create_subprocess_exec(
        "/bin/sh", "-c", _SUPERVISE, "TCode-quick", *command, start_new_session=True, **options)


async def stop(process):
    if process is None:
        return
    if process.returncode is None:
        process.stdin.close()
        if hasattr(process, "terminate_tree"):
            # The connector has no stdin control protocol on Windows.
            with suppress(ProcessLookupError):
                process.terminate_tree()
        else:
            try:
                await asyncio.wait_for(process.wait(), 4)
                return
            except asyncio.TimeoutError:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()
