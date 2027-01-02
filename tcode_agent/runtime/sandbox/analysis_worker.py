"""Isolated one-shot SQL worker. Parent passes the exact sealed module to Python -IBS.

No imports, path, model, shell, script parameters or executable objects from a
dataset. The envelope is not read until process and VM restrictions are active.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import resource
import sqlite3
import sys
import time


def _confine():
    if (
        os.geteuid() == 0
        or not sys.flags.isolated
        or not sys.flags.no_site
        or not sys.flags.dont_write_bytecode
    ):
        raise PermissionError("isolation")
    for key, limit in (
        ("CPU", 10),
        ("DATA", 256 * 1024 * 1024),
        ("FSIZE", 16384),
        ("CORE", 0),
        ("NPROC", 1),
    ):
        kind = getattr(resource, "RLIMIT_" + key)
        hard = resource.getrlimit(kind)[1]
        bound = limit if hard == resource.RLIM_INFINITY else min(hard, limit)
        resource.setrlimit(kind, (bound, bound))
        if resource.getrlimit(kind) != (bound, bound):
            raise PermissionError("resource")
    if sys.platform == "darwin":
        native = ctypes.CDLL("/usr/lib/libsandbox.dylib")
        fn = native.sandbox_init
        fn.argtypes = (
            ctypes.c_char_p,
            ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_char_p),
        )
        fn.restype = ctypes.c_int
        if fn(b"(version 1) (deny default)", 0, ctypes.byref(ctypes.c_char_p())) != 0:
            raise PermissionError("seatbelt")
    elif sys.platform == "linux":
        lib = ctypes.CDLL("libseccomp.so.2")
        lib.seccomp_init.restype = ctypes.c_void_p
        ptr = ctypes.c_void_p(lib.seccomp_init(0x00050001))  # default EPERM
        if not ptr:
            raise PermissionError("seccomp")
        allow = (
            "read write close fstat lseek mmap mprotect munmap mremap brk madvise "
            "rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack exit exit_group futex "
            "getpid gettid getrusage clock_gettime clock_getres getrandom sched_yield"
        )
        for name in allow.split():
            syscall = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
            if syscall >= 0 and lib.seccomp_rule_add(ptr, 0x7FFF0000, syscall, 0):
                raise PermissionError("seccomp_rule")
        if lib.seccomp_load(ptr):
            raise PermissionError("seccomp_load")
        lib.seccomp_release(ptr)
    else:
        raise PermissionError("platform")


def _main():
    deadline = time.monotonic() + 17
    db = sqlite3.connect(":memory:", cached_statements=0)
    db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 8192)
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
    db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 24)
    db.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 32)
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA automatic_index=OFF")
    db.execute("PRAGMA threads=0")
    cap = db.execute("PRAGMA hard_heap_limit=67108864").fetchone()
    if (
        not cap
        or not 0 < cap[0] <= 67108864
        or db.execute("PRAGMA temp_store").fetchone() != (2,)
    ):
        raise PermissionError("sqlite")
    # The only data paths are these two pipes. The memory database has no backing file.
    db.execute(
        "CREATE TABLE t(batch INTEGER, sample_id TEXT, stratum TEXT, actual TEXT, predicted TEXT, version TEXT)"
    )
    db.execute("CREATE INDEX pairs ON t(batch,sample_id)")
    _confine()
    raw = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
    if not raw or len(raw) > 8 * 1024 * 1024:
        raise ValueError("size")
    payload = json.loads(raw.decode("utf-8"))
    sql = payload["sql"]
    if (
        hashlib.sha256(sql.encode()).hexdigest() != sys.argv[1]
        or len(payload["rows"]) > 40000
    ):
        raise ValueError("binding")
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    db.executemany("INSERT INTO t VALUES(?,?,?,?,?,?)", payload["rows"])
    db.execute("PRAGMA query_only=ON")

    def permit(action, table, field, base, trigger):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and table == "t" and base == "main":
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and field in (
            "count",
            "sum",
            "max",
            "min",
            "coalesce",
            "abs",
        ):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(permit)
    db.row_factory = sqlite3.Row
    found = [dict(row) for row in db.execute(sql).fetchmany(9)]
    if not 1 <= len(found) <= 8:
        raise ValueError("rows")
    db.close()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (
        1 if sys.platform == "darwin" else 1024
    )
    if not 0 < peak <= 256 * 1024 * 1024 or time.monotonic() >= deadline:
        raise ValueError("resource")
    output = json.dumps(
        {
            "result": found,
            "engine": sqlite3.sqlite_version,
            "exit": 0,
            "peak_bytes": peak,
            "query": sys.argv[1],
            "sandbox": sys.platform,
            "rows": len(payload["rows"]),
        },
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    if len(output) > 16384:
        raise ValueError("output")
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    try:
        _main()
    except BaseException:  # noqa: BLE001 - suppress all diagnostics from the confined child
        # No user data or source text on failure.
        os._exit(74)
