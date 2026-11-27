"""CI MR: статус, трейс упавшей джобы (с упавшими тестами из артефакта), ручные джобы, джобы пайплайна."""

from __future__ import annotations

from orchestrator.agents.mcp.gitlab_tools import common as C
from orchestrator.agents.mcp.gitlab_tools.common import _STR


# --- тулзы: имя → (схема, обработчик) -------------------------------------
def _ci_health(a):
    ci = C._gl().ci(a["mr"])
    return f"status={ci.get('status')} kind={ci.get('kind')} " f"failed_jobs={ci.get('failed', [])}"


def _ci_trace(a):
    """Ошибки упавшей джобы — с её именем и стадией; мало строк — ещё хвост трейса без таймстемпов. Аудит сессий
    21.11: от трейса оставались «Internal error: 73» и «exit code 8» без имени джобы — ход занял 73 вызова."""
    import re as _re

    from orchestrator.services.gitlab_api.live import trace_errors

    gl = C._gl()
    if not hasattr(gl, "failed_trace"):
        return trace_errors(gl.trace(a["mr"]) or "") or "(трейс пуст)"
    why: dict = {}
    try:
        job, raw = gl.failed_trace(a["mr"], str(a.get("job") or ""), why)
    except TypeError:  # фейк/старый клиент без job/why
        job, raw = gl.failed_trace(a["mr"])
    if not raw:
        return f"(трейса нет: {why.get('reason') or 'упавших джоб нет или трейс пуст'})"
    errs = trace_errors(raw) or ""
    head = f"джоба {job.get('name', '?')} (стадия {job.get('stage', '?')}, id {job.get('id')})"
    if _re.search(r"\*\*\*(Failed|Exception|Timeout)|tests failed out of", raw) and hasattr(gl, "job_artifact"):
        # трейс тестовой джобы — только сводка ctest; подробности упавших тестов — в артефакте полного лога
        from orchestrator.services.vcs.repo import red_excerpt
        from orchestrator.services import identity as _id

        for path in _id.settings().get("ci.test_logs", ["out/tests/full_ctest.log"]) or []:
            log = gl.job_artifact(a["mr"], job.get("id"), path)
            if log:
                errs += f"\n\n— упавшие тесты из артефакта {path} —\n{red_excerpt(log)}"
                break
    if len(errs.splitlines()) < 8:
        tail = [
            _re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z \S+\s*", "", ln)
            for ln in raw.splitlines()[-40:]
            if ln.strip() and "section_" not in ln
        ]
        errs = (errs + "\n\n— хвост трейса —\n" + "\n".join(tail)).strip()
    return f"{head}\n{errs}"


def _ci_job_play(a):
    """Запустить РУЧНУЮ джобу (status manual) последнего пайплайна МОЕГО MR — например conan-lock-update.
    Ревью сессий 21.11 (ADAS-55267): модель трижды искала, как пересобрать conan.lock через ручную джобу CI."""
    gl = C._gl()
    mr = gl.get_mr(a["mr"]) or {}
    if not mr:
        return "MR не найден"
    if not mr.get("mine"):
        return f"{mr['id']}: не мой MR (автор {mr.get('author', '?')}) — ручные джобы запускаю только в своих"
    want = str(a.get("job") or "").strip()
    jobs = gl.jobs(mr["id"])
    manual = [j for j in jobs if j.get("status") == "manual"]
    hit = [j for j in manual if j.get("name") == want] or [j for j in manual if want and want in j.get("name", "")]
    if len(hit) != 1:
        names = ", ".join(j.get("name", "") for j in manual) or "нет"
        return f"ручная джоба «{want}» не найдена однозначно; ручные в последнем пайплайне: {names}"
    j = hit[0]
    gl.play_job(mr["id"], j["id"])
    return (
        f"запущена ручная джоба {j['name']} (стадия {j.get('stage', '?')}, id {j['id']}) в {mr['id']}; "
        "результат — ci_jobs / ci_trace, когда закончится"
    )


TOOLS = {
    "ci_health": (
        {"mr": _STR},
        ["mr"],
        "Статус CI для MR (group/proj!iid): status/kind/failed_jobs.",
        _ci_health,
    ),
    "ci_trace": (
        {"mr": _STR, "job": _STR},
        ["mr"],
        "Лог упавшей джобы MR (отфильтрованные ошибки, упавшие тесты). job — имя или id упавшей джобы (по умолчанию "
        "первая упавшая); пусто — пишет почему (нет пайплайна / нет упавших / трейс пуст).",
        _ci_trace,
    ),
    "ci_jobs": (
        {"mr": _STR},
        ["mr"],
        "CI MR по стадиям и джобам (статус, длительность, ссылки на упавшие/ручные), мержабельность, апрувы.",
        lambda a: C._facts().ci_jobs(C._gl(), a["mr"]),
    ),
    "ci_job_play": (
        {"mr": _STR, "job": _STR},
        ["mr", "job"],
        "Запустить РУЧНУЮ джобу CI (status manual) последнего пайплайна моего MR — например conan-lock-update "
        "(перегенерация conan.lock). Только мои MR и только ручные джобы; имя — как в ci_jobs.",
        _ci_job_play,
    ),
}
