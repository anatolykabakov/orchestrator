"""Вложения Mattermost: список, скачивание, распаковка архивов; сводка перф-трейсов прошивки.

03.12: Тимур выложил в тред архив perf-трейсов прошивки с дедупликацией MQTT — модель не могла его даже скачать
(токена MM у неё нет, curl/tar/xz закрыты белым списком bash). Скачивает и распаковывает MCP (core/services/files —
без выхода за папку, с потолком размера); дальше модель читает файлы сама (cat/head/grep/find, Read — картинки).
"""

from __future__ import annotations

import os
import re

from orchestrator import paths
from orchestrator.core.mcp.gitlab_tools import common as C
from orchestrator.core.mcp.gitlab_tools.common import _NUM, _STR

_ID = re.compile(r"[a-z0-9]{26}")
_IMG = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def _id(v: str) -> str:
    """id поста/файла или permalink (…/pl/<id>) → id."""
    found = _ID.findall(str(v or "").lower())
    return found[-1] if found else str(v or "").strip()


def _dirs() -> tuple[str, ...]:
    var = os.path.join(paths.ROOT, "var")
    return tuple(os.path.realpath(os.path.join(var, d)) for d in ("mm_files", "confluence"))


def _allowed(path: str) -> str:
    """Путь — только внутри скачанного (var/mm_files, var/confluence): распаковка пишет на диск рядом."""
    real = os.path.realpath(path if os.path.isabs(path) else os.path.join(paths.ROOT, path))
    if not any(real == d or real.startswith(d + os.sep) for d in _dirs()):
        raise ValueError(f"{path}: только скачанное — var/mm_files/… или var/confluence/…")
    return real


def _size(n: int) -> str:
    from orchestrator.core.services.files import _size as size

    return size(n)


def _when(at) -> str:
    """Время поста (секунды/миллисекунды эпохи, как в MattermostLive.thread) → «ДД.ММ ЧЧ:ММ»; не число — как есть."""
    import datetime

    try:
        ts = float(at)
    except (TypeError, ValueError):
        return str(at or "")
    return datetime.datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts).strftime("%d.%m %H:%M")


def _list(a):
    rows = C._mm().files(_id(a["post"]), thread=str(a.get("thread", "true")).lower() not in ("0", "false", "no"))
    if not rows:
        return "вложений нет"
    lines = [f"вложений {len(rows)} (id · имя · размер · автор · когда) — скачать: mm_download({{file: id}})"]
    lines += [f"- {r['id']} · {r['name']} · {_size(r['size'])} · {r['author']} · {_when(r['at'])}" for r in rows]
    return "\n".join(lines)


def _unpacked(path: str) -> str:
    from orchestrator.core.services import files

    r = files.unpack(path)
    out = [f"распаковано: {len(r['archives'])} архив(ов)"] + [files.listing(r["dir"])]
    if r["skipped"]:
        out.append(f"пропущено (ссылки/устройства): {len(r['skipped'])} — " + ", ".join(r["skipped"][:5]))
    if any(f.startswith("perf.stat") for _, _, fs in os.walk(r["dir"]) for f in fs):
        out.append(f"перф-трейсы: perf_summary({{dir: \"{r['dir']}\"}})")
    return "\n".join(out)


def _download(a):
    from orchestrator.core.services import files

    path = C._mm().download(_id(a["file"]))
    out = f"скачано: {path} ({_size(os.path.getsize(path))})"
    if path.lower().endswith(_IMG):
        return out + " — картинка: открой её Read по этому пути"
    if path.lower().endswith(".svg"):
        return out + " — флеймграф: flamegraph_top({file})"
    if files.is_archive(path) and str(a.get("unpack", "true")).lower() not in ("0", "false", "no"):
        return out + "\n" + _unpacked(path)
    return out


def _unpack(a):
    from orchestrator.core.services import files

    path = _allowed(a["path"])
    if not files.is_archive(path):
        return f"ERROR: {path}: не архив (.tar[.gz|.xz|.bz2], .tgz, .zip, .gz, .xz, .bz2)"
    return _unpacked(path)


def _perf(a):
    from orchestrator.core.services import perf

    return perf.summary(_allowed(a["dir"]), str(a.get("run") or ""), int(a.get("limit") or 30))


TOOLS = {
    "mm_files": (
        {"post": _STR, "thread": _STR},
        ["post"],
        "Вложения поста Mattermost (post — id или permalink …/pl/<id>; thread: false — только этот пост, по "
        "умолчанию весь тред) → id · имя · размер · автор.",
        _list,
    ),
    "mm_download": (
        {"file": _STR, "unpack": _STR},
        ["file"],
        "Скачать вложение MM (id из mm_files) в var/mm_files/<id>/ (до 500 МБ; уже скачанное не качается) → путь. "
        "Архив (.tar.*, .zip, .gz/.xz/.bz2) сразу распаковывается рядом в <архив>.d/ вместе с вложенными архивами "
        "(unpack: false — не распаковывать) → список файлов. Дальше — cat/head/grep/find; картинку — Read.",
        _download,
    ),
    "files_unpack": (
        {"path": _STR},
        ["path"],
        "Распаковать скачанный архив (var/mm_files/… или var/confluence/…) в <архив>.d/ с вложенными архивами, "
        "безопасно (без выхода за папку, ≤4 ГБ) → список файлов.",
        _unpack,
    ),
    "perf_summary": (
        {"dir": _STR, "run": _STR, "limit": _NUM},
        ["dir"],
        "Перф-трейсы прошивки (распакованная папка: на прогон perf.stat.*, perf.rec.*, app_info/) → версия прошивки "
        "(git_info.json), таблица perf stat по прогонам (ядер, ГГц, IPC, промахи кеша, переключения/с) с медианой, "
        "топ функций perf report прогона run (если perf установлен; ядро — по app_info/kallsyms).",
        _perf,
    ),
}
