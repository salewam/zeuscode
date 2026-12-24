"""Explicit, in-memory project decisions."""

import re

from .advisor import _safe_text
from .project_bridge import ROOT


_COMMAND = re.compile(r'^(/Users/money/Desktop/[^\s]+) (запомни: (.+)|решения|забудь решения)$', re.DOTALL)
_MAX_PROJECTS = 128
_MAX_NOTES = 100


class Notes:
    def __init__(self):
        self._projects: dict[str, list[str]] = {}

    def handle(self, text: str) -> str | None:
        match = _COMMAND.fullmatch(text)
        if not match:
            return None
        root, command, note = match.groups()
        if not ROOT.fullmatch(root + ' покажи структуру'):
            return None
        if command == 'решения':
            notes = self._projects.get(root, [])
            return '\n'.join(notes) if notes else 'Решений пока нет.'
        if command == 'забудь решения':
            self._projects.pop(root, None)
            return 'Решения удалены.'
        try:
            _safe_text(note)
        except ValueError:
            return 'Не удалось сохранить: пустой, слишком длинный или чувствительный текст.'
        if root not in self._projects and len(self._projects) >= _MAX_PROJECTS:
            return 'Достигнут предел проектов.'
        notes = self._projects.setdefault(root, [])
        if len(notes) >= _MAX_NOTES:
            return 'Достигнут предел решений проекта.'
        notes.append(note)
        return 'Решение сохранено.'
