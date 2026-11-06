"""Composition root (план §12): собрать settings/services/ledger/runner/scheduler.

Офлайн: ScriptedBackend с demo-responder'ом (маршрут по тегу ROLE:<role>). В проде
сюда встают HTTP-клиент к claude CLI / qwen-серверу и реальные адаптеры источников.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from types import SimpleNamespace

from .core import Context, Ledger, Logger, Settings, load_settings
from .core import SessionStore
from .core import registry
from .services import (
    Coder, Control, FakeGitlab, FakeJira, FakeWorkspace, Runbooks,
    ScriptedBackend,
)

_HERE = os.path.dirname(__file__)


# --------------------------------------------------------------------------
# Офлайн demo-модель: детерминированные ответы по роли (markdown, не JSON)
# --------------------------------------------------------------------------
def demo_responder(prompt: str) -> str:
    p = prompt
    if "ROLE:review" in p:
        if "deactivateDriverAssist" not in p:
            return ""  # нет дефектов — и инструменты дёргать незачем
        if "=== tool_result ===" not in p:
            # ханк мало что говорит — сперва посмотрим вызывающих (ReAct-шаг)
            return "=== tool ===\nname: callers\nsymbol: deactivateDriverAssist\n"
        # увидели вызывающих → вердикт, обогащённый контекстом из инструмента
        return (
            "=== finding ===\n"
            "file: da_node.cpp\n"
            "line: 43\n"
            "severity: high\n"
            "note: deactivateDriverAssist(by_user=true) на срыве EPS съедает боковой "
            "контроль; callers показывают вызов и из safety_monitor.cpp на фолтах — "
            "гейтить здесь синтетическим user-off неверно, гейт по хендшейку\n"
        )
    if "ROLE:verify" in p:
        return "verdict: ok\nreason: подтверждается диффом\n"
    if "ROLE:triage" in p:
        ready = "ready" if ("usability" in p or "unusable" in p) else "needs-info"
        return f"kind: task\nreadiness: {ready}\nsummary: triaged offline\n"
    if "ROLE:plan" in p:
        return (
            "=== step ===\n"
            "repo: local_map_builder\n"
            "title: add lane-usability signal for DA\n"
            "action: derive unusable flag from VisionImageFail and publish to DA\n"
        )
    if "ROLE:judge" in p:
        if "=== tool_result ===" not in p:
            # не верим тексту диффа — смотрим, кто потребляет новую функцию
            return "=== tool ===\nname: callers\nsymbol: computeLaneUsable\n"
        return ("verdict: ok\nreason: дифф покрывает действие; единственный вызывающий "
                "(LaneNode::publish) совместим — не ломается\n")
    if "ROLE:diagnose" in p:
        if "=== tool_result ===" not in p:
            # не гадаем по трейсу — читаем подозрительный файл
            return "=== tool ===\nname: read_file\npath: usable.cpp\n"
        return ("file: usable.cpp\n"
                "cause: laneUsable не проверяет v.imageFail перед сравнением width\n")
    if "ROLE:decide-in-context" in p:     # офлайн: fix (covered/discuss — явно в тестах)
        return "verdict: fix\nmr: ->\nreply: ->\ntask: внести правку\nwhy: ->\n"
    if "ROLE:implement" in p:
        f = "usable.cpp" if "usable.cpp" in p else "lane.cpp"
        return f"status: ok\nfile: {f}\n"
    return ""


class Usage:
    """Учёт «токенов» (в MVP — символы) для бюджета (план §3, §5)."""

    def __init__(self):
        self.calls = 0
        self.chars = 0

    def __call__(self, role, prompt, answer):
        self.calls += 1
        self.chars += len(prompt) + len(answer)


@dataclass
class Environment:
    settings: Settings
    services: SimpleNamespace
    ledger: Ledger
    usage: Usage
    log: Logger

    def ctx_factory(self, run_id: str, dry_run: bool) -> Context:
        return Context(
            settings=self.settings, services=self.services, ledger=self.ledger,
            log=self.log, dry_run=dry_run, run_id=run_id,
        )


def build_environment(state_dir: str, quiet: bool = False, backend=None,
                      live: bool = False, gitlab=None, coder=None,
                      workspace=None, jira=None, verbose: bool = False) -> Environment:
    """Офлайн по умолчанию (fakes+scripted). live=True → qwen-control + aider-кодер.
    gitlab/coder/workspace можно подать явно (напр. GitlabLive с targets для одного MR).
    """
    log = Logger(quiet=quiet, logfile=os.path.join(state_dir, "orchestrator.log"))
    settings = load_settings(
        _read(os.path.join(_HERE, "config", "settings.yaml")),
    )
    ledger = Ledger(os.path.join(state_dir, "ledger.sqlite3"))
    usage = Usage()

    if live:
        from .services import QwenBackend, AiderCoder, RealWorkspace, GitlabLive, JiraLive
        qbase = settings.get("qwen.base_url", "http://localhost:8080/v1")
        qmodel = settings.get("qwen.model", "halogen-qwen3.8-flash-next")
        qkey = settings.get("qwen.api_key", "x")
        backend = backend or QwenBackend(qbase, api_key=qkey, verbose=verbose)
        control = Control(backend, model=qmodel, usage=usage)
        coder = coder or AiderCoder(settings.get("coder.base_url", qbase),
                                    settings.get("coder.model", qmodel), api_key=qkey)
        workspace = workspace or RealWorkspace(settings.get("checkouts", {}))
        gitlab = gitlab or GitlabLive()          # без targets → мои открытые MR
        jira = jira or JiraLive()                # мои тикеты через suite
        from .services import MattermostLive
        mattermost = MattermostLive()
    else:
        backend = backend or ScriptedBackend(responder=demo_responder, verbose=verbose)
        control = Control(backend, model="qwen", usage=usage)
        coder = coder or Coder(backend, model="aider", usage=usage)
        workspace = workspace or FakeWorkspace(_DEMO_TREES)
        gitlab = gitlab or FakeGitlab()
        jira = jira or FakeJira()
        mattermost = None

    services = SimpleNamespace(
        llm=SimpleNamespace(control=control, coder=coder, backend=backend),
        gitlab=gitlab,
        jira=jira,
        mattermost=mattermost,
        sessions=SessionStore(os.path.join(state_dir, "sessions")),
        workspace=workspace,
        runbooks=Runbooks(settings.get("runbooks", {}), base_dir=_HERE),
        usecase_runbooks=Runbooks(settings.get("usecase_runbooks", {}), base_dir=_HERE),
    )
    registry.load_all("orchestrator_mvp.agents")
    return Environment(settings, services, ledger, usage, log)


# Демо-чекаут: ханк диффа трогает da_node.cpp, но функция вызывается ещё и из
# safety_monitor.cpp — это видно только через инструмент callers, не из ханка.
_DEMO_TREES = {
    "adas/software/appware": {
        "da_node.cpp": (
            "#include \"da.h\"\n"
            "void deactivateDriverAssist(bool by_user) {\n"
            "  da_state = STANDBY;\n"
            "  ivi.notify(by_user);\n"
            "}\n"
            "void DaNode::onEps(const Eps& eps) {\n"
            "  if (eps.lca_active == 0) {\n"
            "    deactivateDriverAssist(/*by_user=*/true);\n"
            "  }\n"
            "}\n"
        ),
        "safety_monitor.cpp": (
            "void SafetyMonitor::onFault(const Fault& f) {\n"
            "  if (f.critical) {\n"
            "    deactivateDriverAssist(true);  // immediate stop on fault\n"
            "  }\n"
            "}\n"
        ),
    },
}

# Дерево local_map_builder: lane.cpp (judge task-шага) + usable.cpp (баг для fix_pipeline).
_LMB_TREE = {
    "lane.cpp": (
        "bool computeLaneUsable(const Vision& v) {\n"
        "  return !v.imageFail && width > 0.2;\n"
        "}\n"
        "void LaneNode::publish() {\n"
        "  out.usable = computeLaneUsable(vision_);\n"
        "}\n"
    ),
    "usable.cpp": (
        "bool laneUsable(const Vision& v) {\n"
        "  return width > 0.2;  // BUG: игнорирует v.imageFail (красный CI)\n"
        "}\n"
    ),
}
# Одно дерево под обоими ключами: task-шаг адресует репо коротким именем (из спеки),
# а MR — полным путём проекта. Развилка репо↔проект; в проде — единый маппинг.
_DEMO_TREES["local_map_builder"] = _LMB_TREE
_DEMO_TREES["adas/software/local_map_builder"] = _LMB_TREE


def _read(path: str) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()
