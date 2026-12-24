"""Bounded, content-free inventory of an explicitly selected Desktop project."""

import ast
import json
import os
import re
import stat
import sys
import warnings

BASE = "/Users/money/Desktop"
MAX_OUTPUT = 8500
MAX_FILES = 400
MAX_ENTRIES = 4000
MAX_DEPTH = 8
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024

_SKIP_DIRS = frozenset({"node_modules", "vendor", "venv", "env", "__pycache__", "build", "dist", "target", "coverage", "htmlcov", "site-packages", "bower_components", "history", "backups", "backup", "archive", "archives", "logs", "log", "third_party", "third-party", "deps", "dependencies", "packages"})
_PROJECT_MARKERS = frozenset({".git", ".hg", ".svn", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "pom.xml"})
_EXTENSIONS = frozenset({".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".c", ".h", ".cc", ".cpp", ".hpp", ".rs", ".go", ".java", ".kt", ".swift", ".rb", ".php", ".cs", ".sh", ".css", ".scss", ".html", ".vue", ".svelte", ".sql"})
_SAFE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,47}(?:\.[A-Za-z0-9_-]{1,12})?\Z")
_SAFE_SYMBOL = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}\Z")
_SENSITIVE = re.compile(r"secret|token|password|passwd|credential|private|api[_-]?key|auth|session|cookie|backup|history|dump|vault|wallet|keychain|\.bak|\.old|\.orig|\.save|\.swp|\.tmp|~|[0-9a-f]{24,}|[A-Za-z0-9]{32,}", re.I)
_FLAGS_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FLAGS_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def _safe_name(name: str) -> bool:
    return bool(_SAFE_NAME.fullmatch(name)) and not _SENSITIVE.search(name)


def _safe_symbol(name: str) -> bool:
    return bool(_SAFE_SYMBOL.fullmatch(name)) and not _SENSITIVE.search(name)


def _open_directory(path: str) -> int:
    fd = os.open("/", _FLAGS_DIR)
    try:
        for part in path.split("/"):
            if not part:
                continue
            next_fd = os.open(part, _FLAGS_DIR, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def scan(root: str) -> list[str]:
    """Return structural facts only; reject anything but a direct BASE child."""
    if not isinstance(root, str) or not os.path.isabs(root) or "\x00" in root:
        raise ValueError("Invalid project root")
    base = os.path.normpath(BASE)
    if root != os.path.normpath(root) or os.path.dirname(root) != base:
        raise ValueError("Invalid project root")
    name = os.path.basename(root)
    if not _safe_name(name) or name.lower() in _SKIP_DIRS:
        raise ValueError("Invalid project root")
    try:
        root_fd = _open_directory(root)
    except (OSError, ValueError):
        raise ValueError("Invalid project root") from None

    output = []
    output_bytes = 0
    files = 0
    entries = 0
    total_bytes = 0
    stopped = False

    def emit(line):
        nonlocal output_bytes, stopped
        size = len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + (2 if output else 0)
        if output_bytes + size + 2 > MAX_OUTPUT:
            stopped = True
            return
        output.append(line)
        output_bytes += size

    def visit(fd, prefix, depth):
        nonlocal files, entries, total_bytes, stopped
        if depth:
            for marker in _PROJECT_MARKERS:
                try:
                    os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    return
                return
        try:
            names = []
            with os.scandir(fd) as directory:
                for entry in directory:
                    if len(names) >= MAX_ENTRIES - entries:
                        break
                    names.append(entry.name)
            names.sort()
        except OSError:
            return
        for item in names:
            if stopped or entries >= MAX_ENTRIES or files >= MAX_FILES:
                return
            entries += 1
            if not _safe_name(item):
                continue
            rel = f"{prefix}/{item}" if prefix else item
            try:
                info = os.stat(item, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if depth >= MAX_DEPTH or item.lower() in _SKIP_DIRS:
                        continue
                    child = os.open(item, _FLAGS_DIR, dir_fd=fd)
                    try:
                        visit(child, rel, depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    ext = os.path.splitext(item)[1].lower()
                    if ext not in _EXTENSIONS or info.st_size > MAX_FILE_BYTES:
                        continue
                    file_fd = os.open(item, _FLAGS_FILE, dir_fd=fd)
                    try:
                        actual = os.fstat(file_fd)
                        if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                                or actual.st_size > MAX_FILE_BYTES
                                or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)
                                or total_bytes + actual.st_size > MAX_TOTAL_BYTES):
                            continue
                        chunks = []
                        remaining = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total_bytes) + 1
                        while remaining:
                            chunk = os.read(file_fd, min(65536, remaining))
                            if not chunk:
                                break
                            chunks.append(chunk)
                            remaining -= len(chunk)
                        data = b"".join(chunks)
                    finally:
                        os.close(file_fd)
                    if len(data) > MAX_FILE_BYTES or total_bytes + len(data) > MAX_TOTAL_BYTES:
                        continue
                    files += 1
                    total_bytes += len(data)
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    emit(f"{rel}: {len(text.splitlines())} lines")
                    if ext not in {".py", ".pyi"} or stopped:
                        continue
                    try:
                        tree = ast.parse(text)
                    except (SyntaxError, ValueError, RecursionError, MemoryError):
                        continue
                    for node in ast.walk(tree):
                        if stopped:
                            break
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            if _safe_symbol(node.name):
                                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                                emit(f"{rel}:{node.lineno}: {kind} {node.name}")
                        elif isinstance(node, (ast.Import, ast.ImportFrom)):
                            names = []
                            if isinstance(node, ast.ImportFrom) and node.module:
                                names.extend(node.module.split("."))
                            names.extend(alias.name for alias in node.names)
                            for imported in names:
                                if _safe_symbol(imported):
                                    emit(f"{rel}:{node.lineno}: import {imported}")
                                    if stopped:
                                        break
            except (OSError, ValueError):
                continue

    try:
        visit(root_fd, "", 0)
    finally:
        os.close(root_fd)
    return output

def _review_rows(root: str, paged: bool = False):
    """Collect sanitized Python source using the review safety checks."""
    if not isinstance(root, str) or not os.path.isabs(root) or "\x00" in root:
        raise ValueError("Invalid project root")
    root = os.path.normpath(root)
    name = os.path.basename(root)
    if os.path.dirname(root) != os.path.normpath(BASE) or not _safe_name(name) or name.lower() in _SKIP_DIRS:
        raise ValueError("Invalid project root")
    try:
        root_fd = _open_directory(root)
    except (OSError, ValueError):
        raise ValueError("Invalid project root") from None

    class Sanitizer(ast.NodeTransformer):
        def visit_Constant(self, node):
            if node.value is None or type(node.value) is bool or (type(node.value) is int and node.value in (0, 1)):
                return node
            return ast.copy_location(ast.Constant(value=None), node)

        def visit_JoinedStr(self, node):
            return ast.copy_location(ast.Constant(value=None), node)

        def visit_UnaryOp(self, node):
            if isinstance(node.op, (ast.USub, ast.UAdd)) and isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float, complex):
                return ast.copy_location(ast.Constant(value=None), node)
            return self.generic_visit(node)

        def generic_visit(self, node):
            for field, value in ast.iter_fields(node):
                if isinstance(value, str) and (len(value) > 24 or not _safe_symbol(value)):
                    setattr(node, field, "_")
            if hasattr(node, "body") and isinstance(node.body, list):
                node.body = [part for part in node.body if not (
                    isinstance(part, ast.Expr) and isinstance(part.value, ast.Constant)
                    and isinstance(part.value.value, str)
                )]
                if not node.body:
                    node.body = [ast.Pass()]
            return super().generic_visit(node)

    directories = []
    entries = files = total_bytes = 0

    def visit(fd, prefix, depth):
        nonlocal entries, files, total_bytes
        if depth:
            for marker in _PROJECT_MARKERS:
                try:
                    os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                return
        try:
            with os.scandir(fd) as directory:
                names = sorted(entry.name for entry in directory)
        except OSError:
            return
        group = []
        directory_files = 0
        directories.append(group)
        children = []
        for item in names:
            if not paged and (entries >= MAX_ENTRIES or files >= MAX_FILES or total_bytes >= MAX_TOTAL_BYTES):
                break
            entries += 1
            if not _safe_name(item):
                continue
            rel = f"{prefix}/{item}" if prefix else item
            try:
                info = os.stat(item, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if depth < MAX_DEPTH and item.lower() not in _SKIP_DIRS:
                        children.append((item, rel))
                    continue
                if (not paged and directory_files >= 16) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not item.endswith(".py") or info.st_size > MAX_FILE_BYTES:
                    continue
                file_fd = os.open(item, _FLAGS_FILE, dir_fd=fd)
                try:
                    actual = os.fstat(file_fd)
                    if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or actual.st_size > MAX_FILE_BYTES
                            or (actual.st_dev, actual.st_ino) != (info.st_dev, info.st_ino)):
                        continue
                    chunks = []
                    remaining = (MAX_FILE_BYTES if paged else min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total_bytes)) + 1
                    while remaining:
                        chunk = os.read(file_fd, min(65536, remaining))
                        if not chunk:
                            break
                        chunks.append(chunk)
                        remaining -= len(chunk)
                    data = b"".join(chunks)
                finally:
                    os.close(file_fd)
                if len(data) > MAX_FILE_BYTES or (not paged and total_bytes + len(data) > MAX_TOTAL_BYTES):
                    continue
                files += 1
                directory_files += 1
                total_bytes += len(data)
                tree = ast.parse(data.decode("utf-8"))
                if paged:
                    Sanitizer().visit(tree)
                    ast.fix_missing_locations(tree)
                    file_rows = []
                    for statement in tree.body:
                        code = ast.unparse(statement)
                        while code:
                            part = code[:300]
                            row = {"path": rel, "line": statement.lineno, "code": part}
                            while len(json.dumps(row, ensure_ascii=False).encode("utf-8")) > 600:
                                part = part[:-1]
                                if not part:
                                    raise ValueError("Project path is too long")
                                row["code"] = part
                            file_rows.append(row)
                            code = code[len(part):]
                    if file_rows:
                        directories.append(file_rows)
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    body_nodes = node.body
                    if (body_nodes and isinstance(body_nodes[0], ast.Expr)
                            and isinstance(body_nodes[0].value, ast.Constant)
                            and isinstance(body_nodes[0].value.value, str)):
                        body_nodes = body_nodes[1:]
                    if not body_nodes:
                        continue
                    line = body_nodes[0].lineno
                    body = ast.Module(body=body_nodes, type_ignores=[])
                    body = Sanitizer().visit(body)
                    ast.fix_missing_locations(body)
                    code = ast.unparse(body)
                    row = {"path": rel, "line": line, "code": code}
                    while len(json.dumps(row, ensure_ascii=False).encode("utf-8")) > 600 and row["code"]:
                        row["code"] = row["code"][:-1]
                    if row["code"]:
                        group.append(row)
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError, MemoryError):
                continue
        for item, rel in children:
            try:
                child = os.open(item, _FLAGS_DIR, dir_fd=fd)
                try:
                    visit(child, rel, depth + 1)
                finally:
                    os.close(child)
            except OSError:
                continue

    try:
        visit(root_fd, "", 0)
    finally:
        os.close(root_fd)
    if paged:
        rows = []
        while any(directories):
            for group in directories:
                if group:
                    rows.append(group.pop(0))
        return rows, files
    rows = []
    while any(directories):
        for group in directories:
                row = group.pop(0)
                if len(json.dumps(rows + [row], ensure_ascii=False).encode("utf-8")) <= MAX_OUTPUT:
                    rows.append(row)
    return rows


def review(root: str) -> list:
    """Return sanitized function bodies from a project."""
    return _review_rows(root)


def _page(root: str, number: int):
    rows, files = _review_rows(root, paged=True)
    pages = [[]]
    for row in rows:
        if len(json.dumps(pages[-1] + [row], ensure_ascii=False).encode("utf-8")) > MAX_OUTPUT:
            pages.append([])
        pages[-1].append(row)
    if number >= len(pages):
        raise ValueError("Page out of range")
    return {"page": number, "total": len(pages), "files": files, "rows": pages[number]}



def _client_actions():
    if __package__:
        from . import project_replace
        return project_replace
    # -I excludes the script directory; load only our fixed installed sibling.
    import importlib.util
    spec = importlib.util.spec_from_file_location("zeus_project_actions", os.path.join(os.path.dirname(__file__), "project_replace.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_snapshot(action):
    actions = _client_actions()
    actions.validate_action(action, {"read", "verify"})
    parent, name = actions._parent(action["root"], action["path"])
    try:
        data, _ = actions._read_file(parent, name)
    finally:
        os.close(parent)
    digest = actions._digest(data)
    if action["kind"] == "verify":
        if digest != action["expected_hash"]:
            raise ValueError("stale_file")
        return actions.receipt(action, "readback", before=digest, after=digest)
    text = data.decode("utf-8")
    if len(data) > MAX_OUTPUT or "\x00" in text or re.search(r"\b(?:password|passwd|secret|token|apikey|private_key|api_key)\b", text, re.I):
        raise ValueError("unsafe_content")
    files = [{"path": action["path"], "content": text, "sha256": digest}]
    return actions.receipt(action, "snapshot", before=digest, after=digest, files=files)


def action_main(argv):
    actions = _client_actions()
    if len(argv) != 4 or argv[1] != "action" or not actions.NONCE.fullmatch(argv[2]):
        return
    try:
        action = actions.decode_action(argv[3])
        actions.validate_action(action, {"read", "verify"})
        if action["nonce"] != argv[2]:
            raise ValueError("nonce_mismatch")
        result = actions.run_action(action, read_snapshot)
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, MemoryError):
        return
    print(f"ZPROJECT:{argv[2]}:{json.dumps(result, ensure_ascii=False, separators=(',', ':'))}:END")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "action":
        action_main(sys.argv)
        raise SystemExit(0)
    warnings.simplefilter("ignore")
    nonce = sys.argv[2] if len(sys.argv) in (3, 4) else ""
    if re.fullmatch(r"[0-9a-fA-F]{32}", nonce):
        try:
            mode = sys.argv[3] if len(sys.argv) == 4 else ""
            if re.fullmatch(r"page[0-9]+", mode):
                result = _page(sys.argv[1], int(mode[4:]))
            else:
                result = review(sys.argv[1]) if mode == "review" else scan(sys.argv[1])
        except Exception:
            result = []
    # Keep each record on its own line below OMP's output column limit.
    if isinstance(result, dict) and "rows" in result:
        data = (f'{{"page":{result["page"]},"total":{result["total"]},'
                f'"files":{result["files"]},"rows":[\n'
                + ",\n".join(json.dumps(row, ensure_ascii=False) for row in result["rows"])
                + '\n]}')
    else:
        data = json.dumps(result, ensure_ascii=False, indent=0)
    print(f"ZSCAN:{nonce}:{data}:END")
