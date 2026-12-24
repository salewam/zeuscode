#!/usr/bin/env python3
"""One finite, real Mac-to-candidate project exercise; never run model code.

--driver is trusted local controller code, not provider output. --goal-file is
UTF-8 user-request text (not a fixture/case object). The driver separately sends
read, sharing and write confirmations. Only its exact pending server-issued
helper command may run. Logs contain real responses/receipts, not credentials.

The 720-second budget includes shutdown; 15 seconds are reserved for cleanup.
No listener, tunnel, service, model subprocess, or automatic retry is created.
"""

import argparse
import asyncio
import base64
import importlib.util
import inspect
import json as jsonlib
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import sys
import tempfile

import httpx


PYTHON = "/opt/homebrew/bin/python3"
HELPERS = Path("/Users/money/.local/share/zeuscode-combo/zeuscode_combo")
SCAN = HELPERS / "project_scan.py"
REPLACE = HELPERS / "project_replace.py"
SERVICE = "zeuscode.server.45.87.104.104.ssh"
NONCE = re.compile(r"[0-9a-f]{32}")
MAX_WIRE = 4 * 1024 * 1024
REMOTE_HARNESS = "/tmp/zeus-refactor-expanded-2492d20d8aac/candidate-asgi-stdio.py"


def require(condition, code):
    if not condition:
        raise ValueError(code)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate_json_key")
        obj[key] = value
    return obj


def decode_json(value):
    return jsonlib.loads(value, object_pairs_hook=unique_object)


def checked_file(path):
    require(path.is_absolute() and path.resolve(strict=True) == path,
            "file_path_must_be_canonical")
    info = path.stat()
    require(stat.S_ISREG(info.st_mode), "not_a_regular_file")
    return info


def checked_helpers():
    # The reader imports this exact sibling even in isolated Python mode.
    for path in (SCAN, REPLACE):
        info = checked_file(path)
        require(info.st_uid == os.getuid() and not info.st_mode & 0o022,
                "unsafe_installed_helper_permissions")


def checked_root(root):
    require(root.is_absolute() and root.resolve(strict=True) == root
            and root.is_dir(), "root_must_be_a_canonical_directory")
    require(root.is_relative_to(Path("/Users/money/Desktop"))
            and root != Path("/Users/money/Desktop"), "root_outside_desktop")


def issued_argv(call, root):
    require(isinstance(call, dict) and call.get("type") == "function",
            "invalid_tool_call")
    function = call.get("function")
    require(isinstance(function, dict) and set(function) == {"name", "arguments"}
            and function["name"] == "bash" and isinstance(function["arguments"], str),
            "invalid_tool_function")
    args = decode_json(function["arguments"])
    require(isinstance(args, dict) and set(args) == {"i", "command"}
            and isinstance(args["command"], str), "invalid_tool_arguments")
    words = shlex.split(args["command"])
    require(len(words) in (5, 6), "invalid_helper_argv")
    payload = words[-1]
    require(len(payload) <= 1024 * 1024
            and re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", payload), "invalid_action_payload")
    action = decode_json(base64.b64decode(payload, altchars=b"-_", validate=True))
    require(isinstance(action, dict), "invalid_action")
    kind = action.get("kind")
    require(kind in {"read", "preview", "write", "verify"}, "unsupported_action")
    nonce = action.get("nonce")
    require(isinstance(nonce, str) and NONCE.fullmatch(nonce), "invalid_nonce")
    require(isinstance(action.get("action_id"), str)
            and NONCE.fullmatch(action["action_id"])
            and call.get("id") == "call_zeus_project_" + action["action_id"],
            "action_identity_mismatch")
    require(action.get("root") == str(root), "action_root_mismatch")
    relative = action.get("path")
    require(isinstance(relative, str) and relative and not os.path.isabs(relative)
            and os.path.normpath(relative) == relative
            and ".." not in Path(relative).parts, "unsafe_action_path")
    target = root / relative
    require(target.is_relative_to(root) and target != root, "action_outside_root")
    checked_root(root)
    checked_file(target)
    checked_helpers()
    prefix = [PYTHON, "-ISB", str(SCAN), "action"] if kind in {"read", "verify"} else [PYTHON, "-ISB", str(REPLACE)]
    expected = prefix + [nonce, payload]
    # This is project_bridge._request_action's exact command spelling. No shell
    # constructs, options, environment assignments, Python -c, or extra argv.
    require(words == expected and args["command"] == " ".join(expected),
            "command_is_not_the_fixed_project_helper")
    return words, action


class Processes:
    """Own only subprocesses created here, each in its own process group."""

    def __init__(self):
        self.children = []
        self.ssh = None

    async def spawn(self, *argv, **kwargs):
        task = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, start_new_session=True, stderr=asyncio.subprocess.DEVNULL, **kwargs))
        try:
            proc = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Recover ownership if cancellation raced with process creation.
            proc = await task
            self.children.append(proc)
            raise
        self.children.append(proc)
        return proc

    @staticmethod
    def signal(proc, signum):
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signum)
            except ProcessLookupError:
                pass

    async def close(self):
        ssh = self.ssh
        try:
            if ssh is not None and ssh.stdin is not None:
                try:
                    if ssh.returncode is None:
                        ssh.stdin.write(b'{"stop":true}\n')
                        async with asyncio.timeout(1):
                            await ssh.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                finally:
                    ssh.stdin.close()
            live = [proc for proc in self.children if proc.returncode is None]
            # Non-SSH children may have been interrupted while executing a helper.
            for proc in live:
                if proc is not ssh:
                    self.signal(proc, signal.SIGTERM)
            if live:
                try:
                    async with asyncio.timeout(4):
                        await asyncio.gather(*(proc.wait() for proc in live))
                except TimeoutError:
                    for proc in live:
                        self.signal(proc, signal.SIGTERM)
                    try:
                        async with asyncio.timeout(2):
                            await asyncio.gather(*(proc.wait() for proc in live))
                    except TimeoutError:
                        pass
        finally:
            live = [proc for proc in self.children if proc.returncode is None]
            for proc in live:
                self.signal(proc, signal.SIGKILL)
            if live:
                async with asyncio.timeout(2):
                    await asyncio.gather(*(proc.wait() for proc in live))


async def connect(processes, remote_harness):
    keychain = await processes.spawn(
        "/usr/bin/security", "find-generic-password", "-s", SERVICE, "-w",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
    secret = bytearray()
    read_fd = write_fd = None
    try:
        while True:
            chunk = await keychain.stdout.read(4097 - len(secret))
            if not chunk:
                break
            secret.extend(chunk)
            require(len(secret) <= 4096, "keychain_value_too_long")
        del chunk
        require(await keychain.wait() == 0, "keychain_lookup_failed")
        # security emits one trailing newline; preserve the password itself.
        if secret.endswith(b"\n"):
            del secret[-1:]
        require(bool(secret) and b"\n" not in secret and b"\r" not in secret
                and b"\x00" not in secret, "invalid_keychain_value")
        read_fd, write_fd = os.pipe()
        require(len(secret) + 1 <= os.fpathconf(write_fd, "PC_PIPE_BUF"),
                "keychain_value_too_long")
        secret.append(10)
        require(os.write(write_fd, secret) == len(secret), "password_pipe_failed")
        os.close(write_fd)
        write_fd = None
        # SSH's fixed remote shell only sets cwd and drops privileges; the ASGI
        # harness itself runs as zeuscode with privilege elevation disabled.
        remote_command = (
            "cd " + shlex.quote(os.path.dirname(remote_harness)) + " && exec "
            + shlex.join(["runuser", "-u", "zeuscode", "--", "setpriv",
                          "--no-new-privs", "/opt/zeuscode/venv/bin/python",
                          "-u", "-B", remote_harness])
        )
        proc = await processes.spawn(
            "/opt/homebrew/bin/sshpass", "-d", str(read_fd),
            "/usr/bin/ssh", "-T", "-B", "en0", "-o", "StrictHostKeyChecking=yes",
            "root@45.87.104.104", remote_command,
            pass_fds=(read_fd,), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, limit=MAX_WIRE)
        processes.ssh = proc
        return proc
    finally:
        for index in range(len(secret)):
            secret[index] = 0
        for fd in (read_fd, write_fd):
            if fd is not None:
                os.close(fd)


class StdioClient:
    def __init__(self, process, processes, root, trace):
        self.process = process
        self.processes = processes
        self.root = root
        self.trace = trace
        self.sequence = 0
        self.pending = None
        self.lock = asyncio.Lock()

    async def record(self):
        line = await self.process.stdout.readline()
        require(bool(line) and line.endswith(b"\n"), "harness_closed_or_truncated")
        return decode_json(line)

    async def ready(self):
        require(await self.record() == {"status": "READY"}, "harness_not_ready")

    async def post(self, url, *, headers, json):
        require(url == "/v1/chat/completions" and not headers, "unsupported_request")
        async with self.lock:
            self.sequence += 1
            self.pending = None
            envelope = {"id": self.sequence, "payload": json}
            wire = jsonlib.dumps(envelope, ensure_ascii=False, allow_nan=False).encode() + b"\n"
            require(len(wire) <= MAX_WIRE, "request_too_large")
            self.process.stdin.write(wire)
            await self.process.stdin.drain()
            record = await self.record()
            require(isinstance(record, dict) and set(record) == {"id", "http", "body"}
                    and type(record["id"]) is int and record["id"] == self.sequence,
                    "harness_response_id_mismatch")
            status, body = record["http"], record["body"]
            require(type(status) is int and 100 <= status <= 599, "harness_request_failed")
            self.trace.append({"id": self.sequence, "http": status, "body": body})
            if status == 200 and isinstance(body, dict):
                choices = body.get("choices")
                state = body.get("zeuscode_status")
                if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
                    message = choices[0].get("message")
                    calls = message.get("tool_calls") if isinstance(message, dict) else None
                    if (isinstance(state, dict) and state.get("status") == "pending"
                            and isinstance(calls, list) and len(calls) == 1):
                        self.pending = jsonlib.dumps(calls[0], sort_keys=True)
            request = httpx.Request("POST", "http://candidate.invalid" + url)
            if isinstance(body, str):
                return httpx.Response(status, content=body.encode("utf-8"), request=request)
            return httpx.Response(status, json=body, request=request)

    async def execute(self, call):
        require(self.pending is not None and jsonlib.dumps(call, sort_keys=True) == self.pending,
                "tool_call_was_not_issued_or_already_consumed")
        self.pending = None  # No replay, including after an ambiguous failure.
        argv, action = issued_argv(call, self.root)
        entry = {"tool_call_id": call["id"], "kind": action["kind"],
                 "state": "execution_started", "receipt": None}
        self.trace.append(entry)
        child = await self.processes.spawn(
            *argv, cwd=str(self.root), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, limit=MAX_WIRE)
        stdout, _ = await child.communicate()
        require(child.returncode == 0, "helper_process_failed")
        receipt = stdout.decode("utf-8")
        prefix = "ZPROJECT:" + action["nonce"] + ":"
        require(receipt.startswith(prefix) and receipt.endswith(":END\n")
                and receipt.count("\n") == 1, "helper_receipt_missing_or_ambiguous")
        # Do not parse/re-encode or fabricate a receipt. The driver and gateway
        # validate the original text, including error receipts from the helper.
        entry.update(state="receipt_returned", receipt=receipt)
        return receipt


def write_journal(output, journal):
    # Atomic replacement avoids modifying any hard-linked pre-existing log file.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent,
                                         prefix=".candidate-project-", delete=False) as handle:
            temporary = Path(handle.name)
            jsonlib.dump(journal, handle, ensure_ascii=False, allow_nan=False, indent=2)
            handle.write("\n")
        os.replace(temporary, output)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def run(args):
    deadline = asyncio.get_running_loop().time() + 720
    processes = Processes()
    trace = []
    journal = {"ok": False, "behavior_verified": False, "client_trace": trace}
    try:
        async with asyncio.timeout_at(deadline - 15):
            checked_root(args.root)
            checked_helpers()
            checked_file(args.driver)
            goal_info = checked_file(args.goal_file)
            require(goal_info.st_size <= 128 * 1024, "goal_file_too_large")
            goal = args.goal_file.read_text(encoding="utf-8")
            require(bool(goal.strip()), "empty_user_goal")
            # Import only the caller-selected controller, never model/project code.
            require(not args.driver.is_relative_to(args.root), "driver_inside_target_project")
            sys.dont_write_bytecode = True
            spec = importlib.util.spec_from_file_location("candidate_project_driver", args.driver)
            require(spec is not None and spec.loader is not None, "driver_not_loadable")
            driver = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(driver)
            require(inspect.iscoroutinefunction(getattr(driver, "exercise", None)),
                    "driver_missing_async_exercise")
            proc = await connect(processes, args.remote_harness)
            client = StdioClient(proc, processes, args.root, trace)
            await client.ready()
            result = await driver.exercise(client, {}, str(args.root), goal, client.execute)
            require(isinstance(result, dict), "driver_journal_not_an_object")
            journal = result
    except asyncio.CancelledError:
        journal.update(ok=False, error={"phase": "client", "type": "CancelledError",
                                        "message": "cancelled; inspect real receipts before any retry"})
        raise
    except Exception as exc:
        # Exception strings and subprocess stderr may contain credentials. Never
        # copy them into stdout or the log; the real wire/receipt trace remains.
        journal.update(ok=False, error={"phase": "client", "type": type(exc).__name__,
                                        "message": "client_failed; inspect recorded responses and receipts"})
    finally:
        try:
            async with asyncio.timeout_at(deadline):
                await processes.close()
        except (TimeoutError, OSError):
            journal["ok"] = False
            journal["shutdown_error"] = "owned_process_shutdown_failed"
        finally:
            if processes.ssh is not None:
                journal["ssh_returncode"] = processes.ssh.returncode
                if processes.ssh.returncode != 0:
                    journal["ok"] = False
            # The normal result is the driver's journal. Add transport evidence
            # only if cancellation/failure prevented that result being returned.
            write_journal(args.output, journal)
    return journal.get("ok") is True


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote-harness", default=REMOTE_HARNESS)
    parser.add_argument("--driver", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--goal-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    # SSH passes its remote command through a remote shell. This path grammar
    # excludes every shell metacharacter and cannot supply additional arguments.
    require(re.fullmatch(r"/[A-Za-z0-9_./-]+\.py", args.remote_harness)
            and os.path.normpath(args.remote_harness) == args.remote_harness,
            "unsafe_remote_harness_path")
    require(args.remote_harness == REMOTE_HARNESS, "remote_harness_outside_candidate")
    for name in ("driver", "root", "goal_file"):
        value = getattr(args, name)
        setattr(args, name, Path(os.path.abspath(value)))
    checked_root(args.root)
    output = Path(os.path.abspath(args.output))
    require(output.parent.resolve(strict=True) == output.parent
            and output.parent.is_dir() and not output.is_symlink(), "unsafe_output_path")
    require(not output.is_relative_to(args.root)
            and not output.is_relative_to(HELPERS)
            and output not in {args.driver, args.goal_file, Path(__file__).resolve()},
            "output_overlaps_protected_input")
    args.output = output
    return args


def main():
    try:
        ok = asyncio.run(run(arguments()))
    except KeyboardInterrupt:
        print("Прогон отменён; проверьте журнал перед повтором.")
        return 130
    except Exception:
        print("Прогон не выполнен: ошибка входных данных или сохранения журнала.")
        return 1
    print("Прогон завершён; журнал сохранён." if ok else "Прогон не подтверждён; журнал сохранён.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
