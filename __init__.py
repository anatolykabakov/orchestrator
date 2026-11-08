"""Оркестратор агента-программиста — MVP (zero-dep, offline-first).

Срез архитектуры из orchestrator_redesign_plan.md:
  core/      модель исполнения: Agent (ctx,value)->value · комбинаторы · Context · registry · settings · ledger
  services/  IO за портами: llm (Control+Coder, ScriptedLLM офлайн) · store · fakes
  runtime/   Scheduler (что/когда) + Runner (один триггер) — вне agents/
  agents/    usecase-пайплайны: status · mr_review · task
"""

__all__ = ["core", "services", "runtime", "agents"]
