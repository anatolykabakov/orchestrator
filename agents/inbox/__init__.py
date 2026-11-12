"""inbox — вход от людей: адаптеры источников (gitlab, jira) поверх общего ядра (core).

Схема — docs/inbox_restructure_plan.md. Импорт пакета регистрирует пайплайны адаптеров в реестре
(имена прежние: gitlab_comments, jira_comments — джобы и ledger их знают).
"""

from . import core, gitlab, jira  # noqa: F401 — регистрация в реестре
