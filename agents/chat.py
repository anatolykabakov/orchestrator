"""chat — ИИ-ассистент в Mattermost: обрабатывает сообщения `@qwen` в любом канале.

Демон периодически ищет сообщения пользователя с триггером (settings.chat.trigger)
по всем каналам команды (server-side search), на каждое НОВОЕ запускает ReAct-агента
с инструментами сервера (bash/read_file/write_file) и отвечает тредом под сообщением.
Dedup — по post_id в ledger, чтобы не отвечать дважды. Ответ наружу — под acting-гейтом.
"""
from __future__ import annotations

from ..core import ForEach, Limit, Produce
from ..core import registry
from ..core.errors import SkipItem
from ..services import Tool, build_chat_tools, build_service_tools, run_analysis
from . import prompts
from .taskctx import session


def _summarize(action, target, out, dry) -> str:
    mode = "dry (наружу не пишу)" if dry else "боевой"
    v = out.value if isinstance(out.value, dict) else {}
    keys = ("covered", "fixed", "discuss", "human", "findings", "posted",
            "replied", "actions", "pushed", "mrs", "steps", "opened")
    nums = ", ".join(f"{k}={v[k]}" for k in keys if k in v)
    return (f"{action} {target} [{mode}]: {out.status}. {nums}".rstrip(". ")
            + f" | run_id={out.run_id}")


def build_usecase_tools(ctx) -> dict:
    """Юзкейсы orchestrator как ТУЛЗЫ чат-агента: модель сама зовёт run_review(mr_url) и т.п.
    Каждая запускает пайплайн на КОНКРЕТНОМ MR/тикете через Runner и возвращает сводку.
    live=true → пишет наружу (комменты/пуш); по умолчанию dry (безопасно)."""
    from ..runtime import Runner
    from ..core import Context
    gl = ctx.services.gitlab

    def _factory(run_id, dr):
        return Context(settings=ctx.settings, services=ctx.services, ledger=ctx.ledger,
                       log=ctx.log, dry_run=dr, run_id=run_id)

    def _live(a) -> bool:
        return str(a.get("live", "")).lower() in ("1", "true", "yes", "да", "боевой")

    def _on_mr(a, fn_name, label):
        url = a.get("mr_url", "")
        mr = gl.get_mr(url) if (url and hasattr(gl, "get_mr")) else None
        if not mr:
            return f"ERROR: не нашёл MR по ссылке {url!r}"
        dry = not _live(a)
        out = Runner(_factory, ctx.ledger).run(registry.resolve(fn_name), mr,
                                               dry_run=dry, job=f"chat:{label}")
        return _summarize(label, mr["id"], out, dry)

    def _task(a):
        dry = not _live(a)
        key = (a.get("ticket") or "").strip()
        tickets = [{"id": key}] if key else None       # task-пайплайн = ForEach над тикетами
        out = Runner(_factory, ctx.ledger).run(registry.resolve("task"), tickets,
                                               dry_run=dry, job="chat:task")
        return _summarize("task", key, out, dry)

    mr_params = [("mr_url", True), ("live", False)]
    return {
        "run_review": Tool("run_review", mr_params,
                           lambda a: _on_mr(a, "review.one_mr", "mr_review"), read_only=False,
                           desc="Сделать код-ревью MR по ссылке. live=true — писать findings в MR, "
                                "иначе dry (только посчитать). Напр. mr_url=https://…/merge_requests/18."),
        "fix_comments": Tool("fix_comments", mr_params,
                             lambda a: _on_mr(a, "fix_comments.one_mr", "fix_comments"), read_only=False,
                             desc="Разобрать ревью-комменты на СВОём MR (covered/fix/discuss) и "
                                  "ответить/запушить. live=true — писать наружу, иначе dry."),
        "fix_pipeline": Tool("fix_pipeline", mr_params,
                             lambda a: _on_mr(a, "fix_pipeline.one_mr", "fix_pipeline"), read_only=False,
                             desc="Довести MR до мёржабл: rebase/retry/lint-fix/код-фикс по ссылке. "
                                  "live=true — писать наружу, иначе dry."),
        "run_task": Tool("run_task", [("ticket", False), ("live", False)], _task, read_only=False,
                         desc="Запустить обработку задач/бэклога (опц. ticket=ADAS-NNNNN). "
                              "live=true — открывать MR и писать, иначе dry."),
    }


@registry.agent("chat.poll")
def poll(ctx, _params):
    mm = ctx.services.mattermost
    if mm is None or not hasattr(mm, "poll_mentions"):
        ctx.log.info("chat: mattermost недоступен — пропуск")
        return []
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    msgs = mm.poll_mentions(trigger, limit=ctx.settings.get("chat.poll_limit", 20))
    fresh = [m for m in msgs if not ctx.ledger.done("chat", m["post_id"])]
    ctx.log.info(f"chat: {len(msgs)} с «{trigger}», {len(fresh)} новых")
    return fresh


@registry.agent("chat.handle_one")
def handle_one(ctx, msg):
    trigger = ctx.settings.get("chat.trigger", "@qwen")
    query = msg["text"].replace(trigger, "").strip()
    if not query:
        raise SkipItem(f"{msg['post_id']}: пустой запрос")
    # сессия = тред: читаем прошлые ходы (сводка + изначальный вопрос + N последних), чтобы
    # отвечать как в беседе — доуточнения/чат. Структура как в курсе: system + контекст + вопрос.
    sess = session(ctx, f"thread-{msg.get('root_id') or msg['post_id']}")
    recall = sess.digest() if sess else ""
    user = ((f"# ПРЕДЫДУЩИЕ ХОДЫ ЭТОГО ТРЕДА (та же беседа @qwen — учитывай контекст)\n"
             f"{recall}\n\n# НОВОЕ СООБЩЕНИЕ\n" if recall else "") + query)
    tools = build_chat_tools(root=ctx.settings.get("chat.root", "~"),
                             timeout=ctx.settings.get("chat.bash_timeout", 120))
    # те же сервисы, что у orchestrator: GitLab(read) + Jira(поиск/создание).
    tools.update(build_service_tools(
        gitlab=ctx.services.gitlab, jira=ctx.services.jira,
        jira_base=ctx.settings.get("jira.url", ""),
        act=ctx.acting,
        audit=lambda a, t, s, d: ctx.ledger.audit(a, t, s, d, run_id=ctx.run_id)))
    tools.update(build_usecase_tools(ctx))      # запуск юзкейсов (review/fix/task) из чата
    traj = run_analysis(ctx.services.llm.control, prompts.CHAT_SYS, user, tools,
                        max_steps=ctx.settings.get("chat.max_steps", 10), log=ctx.log,
                        truncate=ctx.settings.get("chat.tool_truncate", 6000),
                        runbook=ctx.services.usecase_runbooks.get("chat"))
    answer = (traj.final or "").strip() or "(не удалось сформировать ответ)"
    answer = answer[:ctx.settings.get("chat.max_reply_chars", 8000)]
    if ctx.acting("reply mattermost", msg["post_id"]):
        ctx.services.mattermost.reply(msg["channel_id"], answer, root_id=msg["root_id"])
    # помечаем обработанным только когда реально ответили (в dry переответит в проде)
    if not ctx.dry_run:
        ctx.ledger.mark("chat", msg["post_id"])
    ctx.ledger.audit("chat.reply", msg["post_id"], "ok" if not ctx.dry_run else "dry",
                     query[:60], run_id=ctx.run_id)
    # дописываем новый ход треда (вопрос + трейс + ответ) — для следующих доуточнений
    if sess:
        sess.user(query)
        sess.record_trajectory(traj, label="chat")
        sess.assistant(answer)
        sess.compact_if_needed()
        sess.save()
    return {"post": msg["post_id"], "steps": len(traj.steps), "chars": len(answer)}


@registry.agent("chat.report")
def report(ctx, results):
    results = [r for r in results if r]
    ctx.log.info(f"chat готово: ответов={len(results)} "
                 f"tool_calls={sum(r['steps'] for r in results)}")
    return {"handled": len(results), "details": results}


chat = registry.pipeline("chat", [
    Produce(lambda ctx: None),
    poll,
    Limit(lambda ctx: ctx.settings.get("chat.max_per_run", 5)),
    ForEach(handle_one, on_error="collect"),
    report,
])
