"""One-shot Linux checks. No model code runs before namespace isolation."""

import asyncio
import contextlib
import ctypes
import errno
import io
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import sqlite3
import stat
import sys
import sysconfig
import tempfile
import time
from dataclasses import dataclass


MAX_INPUT = 131072
MAX_OUTPUT = 65536
WALL_SECONDS = 8.0


@dataclass(frozen=True)
class Execution:
    status: str
    value: object = None
    output: str = ""
    reason: str = ""


def _constant(value):
    raise ValueError("Non-finite JSON value")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def loads(text):
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_constant)


def _launcher():
    if sys.platform != "linux":
        return None
    for name in ("/usr/bin/unshare", "/bin/unshare"):
        path = Path(name)
        try:
            info = path.stat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022 and os.access(path, os.X_OK):
            return str(path)
    return None


def _copy_stdlib(root):
    stdlib = Path(sysconfig.get_path("stdlib"))
    source = stdlib.resolve()
    if not source.is_dir():
        raise OSError("Python standard library unavailable")

    def ignore(directory, names):
        ignored = []
        for name in names:
            path = Path(directory) / name
            if name in {"site-packages", "dist-packages", "__pycache__", "test", "tests",
                        "idlelib", "tkinter", "ensurepip", "venv", "sitecustomize.py", "usercustomize.py"} or name.startswith((".", "config-")) or path.is_symlink():
                ignored.append(name)
            elif Path(directory) == source and name != "lib-dynload" and name.split(".")[0] not in sys.stdlib_module_names:
                ignored.append(name)
            elif path.is_file() and not name.endswith((".py", ".so")):
                ignored.append(name)
        return ignored

    # Preloaded packages retain absolute __path__ and spec search locations.
    # Keep their interpreter-derived paths valid inside the copied root.
    shutil.copytree(source, root / stdlib.relative_to("/"), ignore=ignore)


async def _read_limited(stream):
    data = bytearray()
    while True:
        part = await stream.read(4096)
        if not part:
            return bytes(data)
        data.extend(part)
        if len(data) > MAX_OUTPUT:
            raise ValueError("output_limit")


async def _terminate(process):
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await process.wait()


async def execute(kind, payload, *, deadline=None):
    """Return execution evidence, or blocked; never fall back to host exec."""
    launcher = _launcher()
    if launcher is None:
        return Execution("blocked", reason="linux_namespace_runner_unavailable")
    try:
        body = json.dumps({"kind": kind, "payload": payload}, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        return Execution("error", reason="invalid_check_payload")
    if len(body) > MAX_INPUT:
        return Execution("blocked", reason="input_limit")
    remaining = WALL_SECONDS if deadline is None else min(WALL_SECONDS, deadline - time.monotonic())
    if remaining <= 0:
        return Execution("error", reason="deadline")
    # Capture namespace identities before spawning, not from caller-provided metadata.
    try:
        namespaces = {name: os.readlink(f"/proc/self/ns/{name}") for name in ("user", "mnt", "net", "pid")}
    except OSError:
        return Execution("blocked", reason="namespace_inspection_unavailable")
    process = None
    tasks = []
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="zeus-check-") as temporary:
        root = Path(temporary) / "root"
        root.mkdir()
        (root / "work").mkdir()
        try:
            _copy_stdlib(root)
            remaining -= time.monotonic() - started
            if remaining <= 0:
                return Execution("error", reason="deadline")
            process = await asyncio.create_subprocess_exec(
                launcher, "--user", "--map-root-user", "--mount", "--net", "--pid",
                "--fork", "--kill-child=KILL", sys.executable, "-I", "-S",
                str(Path(__file__).resolve()), "--isolated", str(root),
                json.dumps(namespaces),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=temporary,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONHASHSEED": "0"},
                start_new_session=True,
            )
            async def collect():
                process.stdin.write(body)
                await process.stdin.drain()
                process.stdin.close()
                tasks.extend((asyncio.create_task(_read_limited(process.stdout)),
                              asyncio.create_task(_read_limited(process.stderr))))
                out, err = await asyncio.gather(*tasks)
                await process.wait()
                return out, err

            out, err = await asyncio.wait_for(collect(), remaining)
            if process.returncode != 0:
                # The fixed launcher reserves 77 for isolation setup failure.
                state = "blocked" if process.returncode == 77 or (process.returncode > 0 and err.startswith(b"unshare:")) else "error"
                return Execution(state, output=err.decode("utf-8", "replace")[:2000], reason="sandbox_start_or_exit")
            result = loads(out.decode("utf-8"))
            if not isinstance(result, dict) or set(result) != {"status", "value", "output", "reason"}:
                raise ValueError("invalid_receipt")
            if result["status"] not in {"completed", "fail", "error"} or not isinstance(result["output"], str) or not isinstance(result["reason"], str):
                raise ValueError("invalid_receipt")
            return Execution(**result)
        except asyncio.CancelledError:
            if process is not None:
                await _terminate(process)
            raise
        except asyncio.TimeoutError:
            return Execution("error", reason="timeout")
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            return Execution("error" if process is not None else "blocked", reason=str(error)[:200])
        finally:
            if process is not None:
                await _terminate(process)
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)


def _seccomp(libc):
    # Allow only filesystem operations inside chroot and ordinary Python runtime
    # syscalls. No sockets, new processes, exec, ptrace, namespaces or mounts.
    machine = platform.machine()
    if machine == "x86_64":
        architecture = 0xC000003E
        allowed = {0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17,
                   19, 20, 21, 22, 23, 24, 25, 28, 32, 33, 35, 39, 60, 63, 72,
                   73, 74, 75, 76, 77, 78, 79, 80, 82, 83, 84, 85, 86, 87,
                   89, 90, 91, 95, 96, 97, 98, 99, 102, 104, 107, 108, 110,
                   111, 121, 131, 137, 138, 158, 186, 201, 202, 217, 218,
                   228, 230, 231, 234, 257, 258, 262, 263, 264, 265, 267,
                   269, 270, 271, 273, 280, 292, 293, 302, 318, 332, 334, 436}
    elif machine in {"aarch64", "arm64"}:
        architecture = 0xC00000B7
        allowed = {17, 23, 24, 25, 29, 34, 35, 38, 48, 49, 50, 52, 53, 56,
                   57, 59, 61, 62, 63, 64, 65, 66, 67, 72, 73, 78, 79, 80,
                   82, 93, 94, 96, 98, 99, 101, 113, 115, 124, 129, 131,
                   132, 134, 135, 139, 153, 160, 163, 164, 165, 166, 169,
                   172, 173, 174, 175, 176, 177, 178, 179, 214, 215, 216,
                   222, 226, 233, 261, 278, 291, 293, 436}
    else:
        raise OSError("unsupported_seccomp_architecture")

    class Filter(ctypes.Structure):
        _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte),
                    ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]

    class Program(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("filters", ctypes.POINTER(Filter))]

    rows = [(0x20, 0, 0, 4), (0x15, 1, 0, architecture), (0x06, 0, 0, 0x80000000),
            (0x20, 0, 0, 0)]
    for number in sorted(allowed):
        rows.extend(((0x15, 0, 1, number), (0x06, 0, 0, 0x7FFF0000)))
    rows.append((0x06, 0, 0, 0x00050000 | errno.EPERM))
    filters = (Filter * len(rows))(*(Filter(*row) for row in rows))
    program = Program(len(rows), filters)
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, ctypes.addressof(program), 0, 0) != 0:
        raise OSError("seccomp_unavailable")


def _isolate(root, original):
    import resource
    import decimal  # Load trusted native dependencies before chroot.
    import math
    if sys.platform != "linux" or set(original) != {"user", "mnt", "net", "pid"}:
        raise OSError("invalid_namespace_setup")
    for name, old in original.items():
        if os.readlink(f"/proc/self/ns/{name}") == old:
            raise OSError("namespace_not_isolated")
    stdlib = Path(sysconfig.get_path("stdlib"))
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]
    libc.prctl.argtypes = [ctypes.c_ulong] * 5
    encoded = os.fsencode(root)
    if libc.mount(None, b"/", None, 1 << 18 | 1 << 14, None) != 0:
        raise OSError("mount_propagation")
    if libc.mount(encoded, encoded, None, 4096 | 16384, None) != 0:
        raise OSError("root_mount")
    if libc.mount(b"tmpfs", encoded + b"/work", b"tmpfs", 2 | 4 | 8, b"size=8m,nr_inodes=256,mode=700") != 0:
        raise OSError("work_mount")
    # Preserve the locked atime policy inherited from the parent mount.
    atime = os.statvfs(root).f_flag & (os.ST_NOATIME | os.ST_NODIRATIME | os.ST_RELATIME)
    if libc.mount(None, encoded, None, 4096 | 32 | 1 | 2 | 4 | 8 | atime, None) != 0:
        raise OSError("readonly_root")
    os.chroot(root)
    os.chdir("/work")
    os.environ.clear()
    sys.path[:] = [str(stdlib), str(stdlib / "lib-dynload")]
    sys.dont_write_bytecode = True
    os.closerange(3, 65536)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
    # Drop every capability, including the ability to escape chroot or remount.
    for number in [value for value in range(64) if value != 8] + [8]:
        libc.prctl(24, number, 0, 0, 0)

    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint), ("pid", ctypes.c_int)]

    class Caps(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint), ("permitted", ctypes.c_uint), ("inheritable", ctypes.c_uint)]

    header = Header(0x20080522, 0)
    caps = (Caps * 2)()
    if libc.capset(ctypes.byref(header), ctypes.byref(caps)) != 0:
        raise OSError("capability_drop")
    _seccomp(libc)


def _sql(payload):
    import re
    identifier = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z")
    def quote(name):
        if not isinstance(name, str) or not identifier.fullmatch(name):
            raise ValueError("invalid_sql_identifier")
        return '"' + name + '"'

    connection = sqlite3.connect(":memory:")
    try:
        for table in payload["tables"]:
            columns = table["columns"]
            definition = ",".join(quote(name) + " " + kind for name, kind in columns)
            connection.execute("CREATE TABLE " + quote(table["name"]) + "(" + definition + ")")
            connection.executemany("INSERT INTO " + quote(table["name"]) + " VALUES (" + ",".join("?" for _ in columns) + ")", table["rows"])
        connection.commit()
        connection.enable_load_extension(False)
        connection.execute("PRAGMA query_only=ON")
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
        def authorize(action, arg1, arg2, database, trigger):
            if action not in allowed or (action == sqlite3.SQLITE_FUNCTION and str(arg2).lower() in {"load_extension", "readfile", "writefile"}):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        connection.set_authorizer(authorize)
        budget = 1000
        def progress():
            nonlocal budget
            budget -= 1
            return int(budget <= 0)
        connection.set_progress_handler(progress, 1000)
        cursor = connection.execute(payload["sql"])
        if cursor.description is None:
            raise ValueError("select_required")
        rows = cursor.fetchmany(1001)
        if len(rows) > 1000:
            raise ValueError("row_limit")
        return {"columns": [column[0] for column in cursor.description], "rows": [list(row) for row in rows]}
    finally:
        connection.close()


def _run(kind, payload):
    if kind == "sql":
        return _sql(payload)
    namespace = {"__name__": "candidate"}
    if kind == "python":
        import ast
        source = compile(payload["source"], "candidate.py", "exec")
        tests = compile(payload["tests"], "checks.py", "exec")
        lines = {node.lineno for node in ast.walk(ast.parse(payload["tests"])) if isinstance(node, ast.Assert)}
        executed = set()
        def trace(frame, event, arg):
            if event == "line" and frame.f_code.co_filename == "checks.py" and frame.f_lineno in lines:
                executed.add(frame.f_lineno)
            return trace
        exec(source, namespace)
        sys.settrace(trace)
        try:
            exec(tests, namespace)
        finally:
            sys.settrace(None)
        if not executed:
            raise ValueError("no_assertions_executed")
        return None
    if kind == "numbers":
        exec(compile(payload["code"], "oracle.py", "exec"), namespace)
        return namespace["calculate"](payload["inputs"])
    raise ValueError("unsupported_adapter")


class _Output(io.StringIO):
    def write(self, text):
        if self.tell() + len(text) > MAX_OUTPUT:
            raise ValueError("output_limit")
        return super().write(text)


def _main():
    # This entry is only the fixed launcher; untrusted source is data until here.
    try:
        if len(sys.argv) != 4 or sys.argv[1] != "--isolated":
            raise ValueError("invalid_launcher")
        payload = loads(sys.stdin.buffer.read(MAX_INPUT + 1))
        _isolate(sys.argv[2], loads(sys.argv[3]))
    except BaseException as error:
        sys.stderr.write("sandbox_setup: " + type(error).__name__ + ": " + str(error)[:200] + "\n")
        return 77
    captured = _Output()
    try:
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            value = _run(payload["kind"], payload["payload"])
        result = {"status": "completed", "value": value, "output": captured.getvalue(), "reason": ""}
        encoded = json.dumps(result, allow_nan=False)
        if len(encoded.encode()) > MAX_OUTPUT:
            raise ValueError("output_limit")
    except AssertionError as error:
        encoded = json.dumps({"status": "fail", "value": None, "output": captured.getvalue()[:2000], "reason": str(error)[:1000] or "assertion_failed"})
    except BaseException as error:
        encoded = json.dumps({"status": "error", "value": None, "output": captured.getvalue()[:2000], "reason": type(error).__name__ + ": " + str(error)[:1000]})
    sys.stdout.write(encoded)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
