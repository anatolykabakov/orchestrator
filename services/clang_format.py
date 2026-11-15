"""clang-format той версии, что пинит CI репы (.pre-commit-config.yaml → mirrors-clang-format): бинарь и
форматирование изменённых C++ файлов. Общее для lint-фикса fix-pipeline и посадки правки модели (land_check):
раньше посадка полагалась только на pre-commit, а тот в контейнере падал до хуков (окружение из github) —
adas/replay!67 ушёл с красным lint (15.11)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

CXX = (".cpp", ".hpp", ".h", ".cc", ".cxx", ".hh")


def pinned_version(wt_path: str) -> str:
    """Версия clang-format, которую пинит CI — из .pre-commit-config.yaml (mirrors-clang-format)."""
    cfg = os.path.join(wt_path, ".pre-commit-config.yaml")
    if not os.path.exists(cfg):
        return ""
    with open(cfg, encoding="utf-8") as f:
        m = re.search(r"mirrors-clang-format.*?rev:\s*v?([0-9][0-9.]*)", f.read(), re.S)
    return m.group(1) if m else ""


def binary(ver: str, log=None) -> str:
    """Бинарь clang-format ТОЧНО версии ver (= CI). Ставим wheel в user-site, если надо.
    Возвращает путь или '' — вызывающий трактует '' как fail-closed (к человеку)."""

    def _match(path):
        if not path:
            return False
        try:
            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=30
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return ver in out

    def _wheel_bin():
        # бинарь из самого wheel (clang_format/data/bin): ~/.local/bin/clang-format бывает битым симлинком —
        # в контейнере он смотрел на pipx хоста (/home/gmktec/.local/share/pipx/…), navigation!254 ушёл к человеку
        try:
            import importlib

            mod = importlib.import_module("clang_format")
            importlib.reload(mod)
            return os.path.join(os.path.dirname(mod.__file__), "data", "bin", "clang-format")
        except Exception:  # noqa: BLE001
            return ""

    cand = os.path.expanduser("~/.local/bin/clang-format")
    for c in (cand, shutil.which("clang-format") or "", _wheel_bin()):
        if _match(c):
            return c
    try:  # идемпотентно: wheel pin == rev CI
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--user", "--quiet", f"clang-format=={ver}"],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log.warn(f"clang-format=={ver} install: {e}")
    for c in (cand, _wheel_bin()):
        if _match(c):
            return c
    return ""




def formatter(wt: str, log=None) -> tuple[str, str]:
    """Бинарь clang-format, которым форматирует CI этой репы → (путь, откуда). Пин mirrors-clang-format —
    wheel ровно этой версии; локальный хук `entry: clang-format` (adas/replay) — CI берёт системный clang-format
    своего образа (unified-dev-image: 20.1.8, как у демона — сверено 15.11), значит и мы — системный.
    Ни того ни другого — ('', причина)."""
    ver = pinned_version(wt)
    if ver:
        cf = binary(ver, log)
        return (cf, f"пин {ver}") if cf else ("", f"не удалось получить clang-format=={ver}")
    cfg = os.path.join(wt, ".pre-commit-config.yaml")
    try:
        text = open(cfg, encoding="utf-8").read()
    except OSError:
        return "", "нет .pre-commit-config.yaml"
    if re.search(r"^\s*entry:\s*clang-format\b", text, re.M):
        cf = shutil.which("clang-format") or ""
        return (cf, "системный (локальный хук CI)") if cf else ("", "нет системного clang-format")
    return "", "clang-format в pre-commit репы не настроен"


def format_changed(wt: str, log=None) -> list[str]:
    """clang-format -i пиненной версии по изменённым (незакоммиченным) C++ файлам чекаута. → отформатированные
    файлы. Нет пина — ничего не делаем (у репы нет clang-format в CI); нет бинаря — пишем в лог."""
    if not os.path.isfile(os.path.join(wt, ".pre-commit-config.yaml")):
        return []
    out = subprocess.run(["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True).stdout
    files = [ln[3:].split(" -> ")[-1] for ln in out.splitlines()]
    files = [f for f in files if f.endswith(CXX) and os.path.isfile(os.path.join(wt, f))]
    if not files:
        return []
    cf, how = formatter(wt, log)
    if not cf:
        if how != "clang-format в pre-commit репы не настроен" and log:
            log.warn(f"clang-format: {how} — правка уйдёт без форматирования (CI lint покраснеет)")
        return []
    before = {f: open(os.path.join(wt, f), "rb").read() for f in files}
    r = subprocess.run([cf, "-i", *files], cwd=wt, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        if log:
            log.warn(f"clang-format упал: {(r.stderr or r.stdout).strip()[:200]}")
        return []
    changed = [f for f in files if open(os.path.join(wt, f), "rb").read() != before[f]]
    if changed and log:
        log.info(f"clang-format ({how}): {', '.join(changed)}")
    return changed
