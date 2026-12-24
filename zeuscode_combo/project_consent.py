"""One-time consent for sharing task text or project snippets with DeepSeek."""

import re
import secrets
import threading
import time
from dataclasses import dataclass, field



_PROJECT = re.compile(r"Desktop/([a-zA-Z0-9_а-яА-ЯёЁ.-]{1,96})(?=/|\s|$)")
_TTL = 180
_LIMIT = 128


@dataclass
class _TaskState:
    revoked: bool = False
    participation: str | None = None
    runner: object = None


@dataclass(frozen=True)
class LegacyTask:
    task_id: str
    deadline: float
    calls_used: int = 0
    _state: _TaskState = field(default_factory=_TaskState, repr=False, compare=False)
    consent_purpose: str = field(default="project", kw_only=True)

    def __post_init__(self):
        if self.consent_purpose not in {"project", "text"}:
            raise ValueError("Неизвестное назначение согласия.")

    @classmethod
    def start(cls, started=None, *, consent_purpose="project"):
        return cls(secrets.token_hex(16), (time.monotonic() if started is None else started) + 600,
                   consent_purpose=consent_purpose)

    def ensure_active(self):
        if self._state.revoked:
            raise ValueError("Проектная задача отменена. Повторите исходную задачу.")
        if time.monotonic() >= self.deadline:
            raise ValueError("Срок общей проектной задачи истёк. Повторите исходную задачу.")
        if self.calls_used >= 8:
            raise ValueError("Исчерпан лимит общей проектной задачи.")

    @property
    def participation(self):
        return self._state.participation

    def select_participation(self, value):
        self.ensure_active()
        if value not in {"local", "joint", "peer"} or self.participation not in {None, value}:
            raise ValueError("Нельзя изменить режим продолжающейся проектной задачи.")
        self._state.participation = value

    def bind_runner(self, runner):
        self.ensure_active()
        self._state.runner = runner

    def release_runner(self, runner):
        if self._state.runner is runner:
            self._state.runner = None

    def revoke(self):
        self._state.revoked = True
        if self._state.runner is not None:
            self._state.runner.cancel()


class Consents:
    def __init__(self):
        self._pending = {}
        self._used = {}
        self._lock = threading.Lock()

    def issue(self, text: str, *, task: LegacyTask, original=None) -> str:
        task.ensure_active()
        match = _PROJECT.search(text) if task.consent_purpose == "project" else None
        if task.consent_purpose == "project" and not match:
            raise ValueError("Не найдено имя проекта.")
        with self._lock:
            now = time.monotonic()
            for entries in (self._pending, self._used):
                for key, entry in list(entries.items()):
                    if entry[0] <= now:
                        del entries[key]
            if len(self._pending) >= _LIMIT:
                self._pending.pop(next(iter(self._pending)))
            token = secrets.token_hex(16)
            while token in self._pending:
                token = secrets.token_hex(16)
            if task.consent_purpose == "text":
                prompt = ("DeepSeek получит только текст этой задачи; чтение файлов/истории/дополнительных материалов этим не разрешается. "
                          "Для согласия ответьте «Разрешаю передачу текста» в течение срока разрешения, "
                          "не позднее 3 минут и общего срока задачи. "
                          f"Подтверждение: {token}. Для отказа: «Отказ».")
            else:
                prompt = (f"Проект {match.group(1)}: DeepSeek получит Python-фрагменты для этой задачи, "
                          "без файлов настроек, ключей и истории запросов. "
                          "Можно ответить «разрешаю передачу фрагментов». Для согласия ответьте «Разрешаю передачу фрагментов» в течение срока разрешения, "
                          "не позднее 3 минут и общего срока задачи. "
                          f"Подтверждение: {token}. Для отказа: «Отказ».")
            self._pending[token] = (min(now + _TTL, task.deadline), text, prompt, task, text if original is None else original)
            return prompt

    def take(self, prompt: str, original: str) -> tuple[str, LegacyTask]:
        with self._lock:
            for key, entry in self._pending.items():
                expires, text, issued, task, bound_original = entry
                if issued == prompt and bound_original == original:
                    del self._pending[key]
                    if time.monotonic() >= expires:
                        break
                    task.ensure_active()
                    if len(self._used) >= _LIMIT:
                        self._used.pop(next(iter(self._used)))
                    self._used[(prompt, original)] = entry
                    return text, task
        raise ValueError("Подтверждение недействительно или устарело.")

    def resume(self, prompt: str, original: str, *, task: LegacyTask) -> tuple[str, LegacyTask]:
        with self._lock:
            entry = self._used.get((prompt, original))
            if task.consent_purpose != "project" or entry is None or entry[3] is not task or time.monotonic() >= entry[0]:
                raise ValueError("Нет действующего согласия для результата чтения.")
            task.ensure_active()
            return entry[1], task

    def task_for_prompt(self, prompt, original):
        with self._lock:
            entry = self._used.get((prompt, original))
            if entry is not None:
                return entry[3]
            for entry in self._pending.values():
                if entry[2] == prompt and entry[4] == original:
                    return entry[3]
        return None

    def revoke(self, task):
        task.revoke()
        with self._lock:
            for entries in (self._pending, self._used):
                for key, entry in list(entries.items()):
                    if entry[3] is task:
                        del entries[key]
