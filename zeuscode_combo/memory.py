import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid


class MemoryStore:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        with self._db:
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, scope TEXT NOT NULL,
                    request_digest TEXT NOT NULL, status TEXT NOT NULL,
                    selected TEXT, verified INTEGER NOT NULL DEFAULT 0,
                    metadata TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS steps (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
                    stage TEXT NOT NULL, model TEXT NOT NULL, usage TEXT NOT NULL,
                    elapsed_ms INTEGER NOT NULL, verdict TEXT, detail TEXT
                );
                CREATE TABLE IF NOT EXISTS lessons (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL,
                    run_id TEXT NOT NULL REFERENCES runs(run_id), text TEXT NOT NULL,
                    evidence TEXT NOT NULL, status TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS lessons_scope_status ON lessons(scope, status);
            """)

    def create_run(self, run_id, scope, request_digest):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO runs (run_id, scope, request_digest, status) VALUES (?, ?, ?, 'running')",
                (run_id, scope, request_digest),
            )

    def record_step(self, run_id, stage, model, usage, elapsed_ms, verdict, detail=None):
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO steps (run_id, stage, model, usage, elapsed_ms, verdict, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, stage, model, json.dumps(usage), elapsed_ms, verdict,
                 json.dumps(detail) if detail is not None else None),
            )

    def finish_run(self, run_id, status, selected=None, verified=False, metadata=None):
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE runs SET status = ?, selected = ?, verified = ?, metadata = ? WHERE run_id = ?",
                (status, selected, int(verified), json.dumps(metadata or {}), run_id),
            )
            if not cursor.rowcount:
                raise ValueError("run not found")

    def get_run(self, run_id):
        with self._lock:
            row = self._db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["verified"] = bool(result["verified"])
            result["metadata"] = json.loads(result["metadata"])
            steps = self._db.execute(
                "SELECT stage, model, usage, elapsed_ms, verdict, detail FROM steps WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
            result["steps"] = [dict(step) for step in steps]
            for step in result["steps"]:
                step["usage"] = json.loads(step["usage"])
                if step["detail"] is not None:
                    step["detail"] = json.loads(step["detail"])
            result["pending_lesson_ids"] = [row["id"] for row in self._db.execute(
                "SELECT id FROM lessons WHERE run_id = ? AND status = 'pending' ORDER BY rowid", (run_id,)
            )]
            return result

    def list_lessons(self, scope, limit=8):
        with self._lock:
            rows = self._db.execute(
                "SELECT id, scope, run_id, text, evidence, status FROM lessons WHERE scope = ? AND status = 'approved' ORDER BY rowid DESC LIMIT ?",
                (scope, max(0, limit)),
            ).fetchall()
            return [dict(row) for row in rows]

    def propose_lesson(self, scope, run_id, text, evidence):
        lesson = {"id": uuid.uuid4().hex, "scope": scope, "run_id": run_id,
                  "text": text, "evidence": evidence, "status": "pending"}
        with self._lock, self._db:
            run = self._db.execute("SELECT scope FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None or run["scope"] != scope:
                raise ValueError("run not found in scope")
            self._db.execute(
                "INSERT INTO lessons (id, scope, run_id, text, evidence, status) VALUES (:id, :scope, :run_id, :text, :evidence, :status)", lesson
            )
        return lesson

    def feedback(self, run_id, accepted: bool, lesson_ids: list[str], evidence: str):
        if not isinstance(accepted, bool):
            raise ValueError("accepted must be a boolean")
        if accepted and (not isinstance(evidence, str) or not evidence.strip()):
            raise ValueError("approval requires evidence")
        ids = list(dict.fromkeys(lesson_ids))
        with self._lock, self._db:
            run = self._db.execute("SELECT scope FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise ValueError("run not found")
            for lesson_id in ids:
                lesson = self._db.execute(
                    "SELECT scope, run_id FROM lessons WHERE id = ?", (lesson_id,)
                ).fetchone()
                if lesson is None or lesson["scope"] != run["scope"] or lesson["run_id"] != run_id:
                    raise ValueError("lesson does not belong to run")
            if accepted:
                self._db.executemany(
                    "UPDATE lessons SET status = 'approved' WHERE id = ? AND status = 'pending'",
                    ((lesson_id,) for lesson_id in ids),
                )
        return {"run_id": run_id, "accepted": accepted, "lesson_ids": ids, "evidence": evidence}

    def delete_lesson(self, scope, lesson_id):
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE lessons SET status = 'deleted', text = '', evidence = '' WHERE id = ? AND scope = ? AND status != 'deleted'",
                (lesson_id, scope),
            )
            return bool(cursor.rowcount)

    def close(self):
        with self._lock:
            self._db.close()
