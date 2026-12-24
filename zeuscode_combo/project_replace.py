"""Client-only, root-bound project actions. Never execute model commands."""

import ast
import base64
import binascii
import hashlib
import json
import os
import re
import stat
import sys
import time

BASE = "/Users/money/Desktop"
MAX_BYTES = 256 * 1024
SKIP = frozenset({"node_modules", "vendor", "venv", "env", "__pycache__", "build", "dist", "target", "coverage", "htmlcov", "site-packages", "bower_components", "history", "backups", "backup", "archive", "archives", "logs", "log", "third_party", "third-party", "deps", "dependencies", "packages"})
SENSITIVE = re.compile(r"password|passwd|secret|private|api.?key|auth|session|cookie|history|dump|vault|wallet|keychain", re.I)
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}")
NONCE = re.compile(r"[0-9a-f]{32}")
HASH = re.compile(r"[0-9a-f]{64}")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
ACTION_KEYS = {"version", "task_id", "action_id", "nonce", "kind", "root", "path", "expected_hash", "patch", "grant"}
PATCH_KEYS = {"path", "before_hash", "old", "new", "result_hash"}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _open_dir(path):
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in path.split("/"):
            if part:
                next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_file(parent, name):
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            raise ValueError("unsafe_file")
        data = bytearray()
        while len(data) <= MAX_BYTES:
            chunk = os.read(fd, min(65536, MAX_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise ValueError("file_too_large")
        return bytes(data), info
    finally:
        os.close(fd)


def _write_new(parent, name, data, mode):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=parent)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise OSError("short_write")
            view = view[count:]
        os.fsync(fd)
    except BaseException:
        os.unlink(name, dir_fd=parent)
        raise
    finally:
        os.close(fd)


def validate_target(root, path):
    if not isinstance(root, str) or not isinstance(path, str):
        raise ValueError("invalid_path")
    if not os.path.isabs(root) or os.path.normpath(root) != root or not root.startswith(BASE + "/"):
        raise ValueError("outside_project")
    if os.path.isabs(path) or os.path.normpath(path) != path:
        raise ValueError("outside_project")
    parts = root[len(BASE) + 1:].split("/") + path.split("/")
    if any(not NAME.fullmatch(part) or part.lower() in SKIP or SENSITIVE.search(part) for part in parts):
        raise ValueError("unsafe_path")
    if os.path.splitext(path)[1] not in {".txt", ".md", ".py"}:
        raise ValueError("unsupported_file")


def _parent(root, path):
    validate_target(root, path)
    fd = _open_dir(root)
    try:
        parts = path.split("/")
        for part in parts[:-1]:
            next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd, parts[-1]
    except BaseException:
        os.close(fd)
        raise


def validate_action(action, kinds):
    if not isinstance(action, dict) or set(action) != ACTION_KEYS or type(action["version"]) is not int or action["version"] != 1:
        raise ValueError("invalid_action")
    if action["kind"] not in kinds or any(not isinstance(action[key], str) or not NONCE.fullmatch(action[key]) for key in ("task_id", "action_id", "nonce")):
        raise ValueError("invalid_action")
    validate_target(action["root"], action["path"])
    expected = action["expected_hash"]
    if not isinstance(expected, str) or (expected and not HASH.fullmatch(expected)):
        raise ValueError("invalid_hash")
    if action["kind"] == "read":
        if expected or action["patch"] is not None or action["grant"] is not None:
            raise ValueError("invalid_read")
    elif action["kind"] == "verify":
        if not expected or action["patch"] is not None or action["grant"] is not None:
            raise ValueError("invalid_verification")
    else:
        patch = action["patch"]
        if not isinstance(patch, dict) or set(patch) != PATCH_KEYS or not all(isinstance(value, str) for value in patch.values()):
            raise ValueError("invalid_patch")
        if patch["path"] != action["path"] or patch["before_hash"] != expected or not HASH.fullmatch(expected) or not HASH.fullmatch(patch["result_hash"]):
            raise ValueError("invalid_patch")
        if not patch["old"] or patch["old"] == patch["new"] or len(patch["old"].encode()) > MAX_BYTES or len(patch["new"].encode()) > MAX_BYTES:
            raise ValueError("invalid_patch")
        if action["kind"] == "preview" and action["grant"] is not None:
            raise ValueError("invalid_preview")


def proposal_hash(root, patch):
    return _digest(json.dumps({"root": root, "patch": patch}, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _check_grant(action):
    grant = action["grant"]
    keys = {"id", "task_id", "root", "path", "before_hash", "proposal_hash", "expires_at"}
    if not isinstance(grant, dict) or set(grant) != keys:
        raise ValueError("invalid_grant")
    if not isinstance(grant["id"], str) or not NONCE.fullmatch(grant["id"]):
        raise ValueError("invalid_grant")
    if any(grant[key] != action[key] for key in ("task_id", "root", "path")) or grant["before_hash"] != action["expected_hash"] or grant["proposal_hash"] != proposal_hash(action["root"], action["patch"]):
        raise ValueError("grant_mismatch")
    # Gateway deadlines use monotonic time; only this bounded UTC expiry crosses hosts.
    if type(grant["expires_at"]) not in (int, float) or not time.time() < grant["expires_at"] <= time.time() + 241:
        raise ValueError("expired_grant")


def receipt(action, status, *, before="", after="", backup="", error="", files=None):
    return {"version": 1, "task_id": action["task_id"], "action_id": action["action_id"], "nonce": action["nonce"], "kind": action["kind"], "root": action["root"], "path": action["path"], "status": status, "before_hash": before, "after_hash": after, "proposal_hash": proposal_hash(action["root"], action["patch"]) if isinstance(action["patch"], dict) else "", "backup_path": backup, "error": error, "files": files if files is not None else []}


def replace(action):
    validate_action(action, {"preview", "write"})
    if action["kind"] == "write":
        _check_grant(action)
    parent, name = _parent(action["root"], action["path"])
    temp = None
    try:
        original, info = _read_file(parent, name)
        before = _digest(original)
        if before != action["expected_hash"]:
            raise ValueError("stale_file")
        text = original.decode("utf-8")
        patch = action["patch"]
        if text.count(patch["old"]) != 1:
            raise ValueError("replacement_not_unique")
        result = text.replace(patch["old"], patch["new"], 1).encode("utf-8")
        if len(result) > MAX_BYTES or _digest(result) != patch["result_hash"]:
            raise ValueError("result_mismatch")
        if name.endswith(".py"):
            ast.parse(result.decode("utf-8"), filename=action["path"])
        if action["kind"] == "preview":
            return receipt(action, "preview", before=before, after=patch["result_hash"])
        grant = action["grant"]
        backup = name + ".bak_" + grant["id"]
        temp_name = name + ".tmp_" + action["nonce"]
        mode = stat.S_IMODE(info.st_mode)
        _write_new(parent, temp_name, result, mode)
        temp = temp_name
        current, current_info = _read_file(parent, name)
        if (current_info.st_dev, current_info.st_ino) != (info.st_dev, info.st_ino) or _digest(current) != before:
            raise ValueError("stale_file")
        _check_grant(action)
        # O_EXCL backup is also the persistent single-use claim for this grant.
        _write_new(parent, backup, original, mode)
        _check_grant(action)
        os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        temp = None
        os.fsync(parent)
        actual, _ = _read_file(parent, name)
        if actual != result:
            raise OSError("verification_failed")
        relative_backup = os.path.join(os.path.dirname(action["path"]), backup)
        return receipt(action, "applied", before=before, after=_digest(actual), backup=relative_backup)
    finally:
        if temp is not None:
            os.unlink(temp, dir_fd=parent)
        os.close(parent)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def load_json(text):
    return json.loads(text, object_pairs_hook=_unique_object)


def decode_action(payload):
    if not isinstance(payload, str) or len(payload) > 4 * MAX_BYTES or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", payload):
        raise ValueError("invalid_payload")
    return load_json(base64.b64decode(payload, altchars=b"-_", validate=True).decode("utf-8"))


def run_action(action, handler):
    try:
        return handler(action)
    except (ValueError, OSError, UnicodeError, SyntaxError, RecursionError, MemoryError) as exc:
        reason = "stale_file" if isinstance(exc, ValueError) and str(exc) == "stale_file" else "action_failed"
        return receipt(action, "error", error=reason)


def main(argv):
    if len(argv) != 3 or not NONCE.fullmatch(argv[1]):
        return
    nonce = argv[1]
    try:
        action = decode_action(argv[2])
        validate_action(action, {"preview", "write"})
        if action["nonce"] != nonce:
            raise ValueError("nonce_mismatch")
        result = run_action(action, replace)
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error, RecursionError, MemoryError):
        return
    print(f"ZPROJECT:{nonce}:{json.dumps(result, ensure_ascii=False, separators=(',', ':'))}:END")


if __name__ == "__main__":
    main(sys.argv)
