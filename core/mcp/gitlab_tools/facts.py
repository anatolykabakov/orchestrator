"""Факты о сборке и моей работе (core/services/facts) как инструменты."""

from __future__ import annotations

from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _STR

TOOLS = {
    "build_contents": (
        {"ref": _STR},
        ["ref"],
        "Что в сборке прошивки adcu_soc_sw: коммит, ветки и теги с ним, версии ВСЕХ пакетов (conan.lock), коммит "
        "аддона. ref — бэг BAG_… (версия на момент записи), коммит, ветка, тег, номер/URL пайплайна или джобы "
        "прошивки. На «есть ли X в сборке / какая версия LMB на машине / на чём катали» — это.",
        lambda a: C._facts().build_contents(C._gl(), a["ref"]),
    ),
    "where_fix": (
        {"ref": _STR},
        ["ref"],
        "Где фикс: тикет ADAS-N или MR → по каждому смерженному MR первый тег пакета с фиксом и есть ли он в "
        "adcu master и в свежих ветках заездов/наката (temp/da_*, test/*). На «доехал ли фикс до машины / в "
        "какой версии / можно ли катать».",
        lambda a: C._facts().where_fix(C._gl(), a["ref"], C._jira()),
    ),
    "config_at": (
        {"ref": _STR},
        ["ref"],
        "Какие ноды включены в сборке (node_run_config): у бэга — фактический на момент записи, иначе из аддона "
        "на коммите прошивки. ref — как у build_contents.",
        lambda a: C._facts().config_at(C._gl(), a["ref"]),
    ),
    "config_diff": (
        {"a": _STR, "b": _STR},
        ["a", "b"],
        "Разница двух сборок: версии пакетов, ноды, файлы конфигов аддона. На «чем отличается сборка A от B / "
        "что поменялось между заездами».",
        lambda a: C._facts().config_diff(C._gl(), a["a"], a["b"]),
    ),
    "increment": (
        {"from_ref": _STR, "to_ref": _STR, "packages": _STR},
        ["from_ref", "to_ref"],
        "Что едет в сборке to_ref по сравнению с from_ref (ветки наката test/…, temp/da_*, master, бэги, пайплайны): "
        "пакеты с другой версией и смерженные MR в репо пакета между версиями. packages — только эти (через "
        "запятую, например local_map_builder,navigation). Для инкремента в «Сборку на накат» и changelog: факты "
        "отсюда, текст 1–2 предложения — твой.",
        lambda a: C._facts().increment(C._gl(), a["from_ref"], a["to_ref"], a.get("packages") or ""),
    ),
    "my_mrs": (
        {},
        [],
        "Мои открытые MR одним списком: что мешает мержу (апрув, CI, треды, конфликт, черновик), дата обновления.",
        lambda a: C._facts().my_mrs(C._gl()),
    ),
}
