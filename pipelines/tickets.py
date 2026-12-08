"""Тикеты — выключенные джобы.

    jira_close:  мои тикеты, все MR смержены -> «Готово» / вопрос «закрыть?»
    close_plan:  что сделать, чтобы закрыть задачи и эпики -> шаги «до закрытия»
    task_review: тикет против всех его MR -> пробелы в work / к тебе
    lessons:     уроки закрытых задач -> предложения в рунбуки
"""
from orchestrator.agents.care.tickets import close as CL
from orchestrator.agents.care.tickets import close_plan as CP
from orchestrator.agents.care.tickets import lessons as LS
from orchestrator.agents.care.tickets import task_review as TR
from orchestrator.core import ForEach, Limit, registry

jira_close = registry.pipeline(
    "jira_close", [CL.select, ForEach(CL.one, on_error="collect"), CL.report], "Закрытие тикетов со смерженными MR"
)
close_plan = registry.pipeline(
    "close_plan", [CP.select, CP.order, ForEach(CP.one, on_error="collect"), CP.report], "Шаги до закрытия задач"
)
task_review = registry.pipeline(
    "task_review",
    [TR.select, Limit("task_review.max_per_run", 2), ForEach(TR.review_one, on_error="collect"), TR.report],
    "Ревью задачи целиком: тикет против MR",
)
lessons = registry.pipeline(
    "lessons", [LS.select, Limit(2), ForEach(LS.lessons_one, on_error="collect"), LS.report], "Уроки задач в рунбуки"
)
