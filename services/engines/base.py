"""Общая основа движков ходов модели (opencode, Claude Code, заглушки): необязательные операции с сессиями по
умолчанию ничего не делают — код джоб зовёт их без hasattr(eng, …) (02.12: 5 таких проверок)."""

from __future__ import annotations


class EngineBase:
    name = "opencode"  # ключ сессий в ledger и резюме; Claude Code переопределяет ("claude")

    def label_session(self, session_id: str, label: str) -> bool:
        """Подпись сессии в списке движка; движок без списка сессий — нет (False)."""
        return False

    def archive_session(self, session_id: str) -> bool:
        """Убрать сессию из списка, не удаляя; движок без архива — нет (False)."""
        return False

    def delete_session(self, session_id: str, cwd: str) -> None:
        """Удалить сессию (одноразовые форки); движок без хранилища сессий — ничего."""
        return None
