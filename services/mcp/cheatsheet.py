"""Шпаргалка сигнатур MCP (orcgitlab, orcbags) для инструкций opencode — одна строка на инструмент.

26.11 (проверка ревью сессий 25.11): модель подбирала параметры вслепую — jira_issue({ticket}) вместо {key},
build_contents({commit}) вместо {ref}, по 2–3 вызова search() ради сигнатуры в каждой сессии (55514, 55322,
55323). Каталог Code Mode перечисляет инструменты, но параметры модель там не находила. Файл кладётся в
instructions (deploy/opencode-agents.json) — один раз на сессию, не в каждый ход; тест держит его в синхроне
с TOOLS.

Обновить: python3 -m orchestrator.services.mcp.cheatsheet > config/opencode/mcp_cheatsheet.md
"""

from __future__ import annotations

HEAD = (
    "# Инструменты MCP — сигнатуры\n\n"
    "Вызов из execute: `await tools.<сервер>.<имя>({параметр: значение})`. `*` — обязательный, остальные — по\n"
    "необходимости. Значения — строки (\"20\"); start/end/max_chars у gitlab_file — можно и числом. Сигнатуры\n"
    "здесь — search() ради них не нужен.\n"
)


def render() -> str:
    from orchestrator.services.mcp import bags as mcp_bags
    from orchestrator.services.mcp import gitlab as mcp_gitlab

    out = [HEAD]
    for server, mod in (("orcgitlab", mcp_gitlab), ("orcbags", mcp_bags)):
        out.append(f"\n## {server}\n")
        for name, (props, required, _desc, _h) in sorted(mod.TOOLS.items()):
            args = ", ".join(f"{k}{'*' if k in required else ''}" for k in props)
            out.append(f"- {name}({args})")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    print(render(), end="")
